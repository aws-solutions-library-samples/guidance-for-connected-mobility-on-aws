//
//  PhotoQuestionTests.swift
//  MeridianMotorsCompanionTests
//
//  AVX spec 2026-11-10-oem-owner-assistant Task 5.3: a photo question is a JPEG, long
//  edge ≤ 1568 px, ≤ 3.75 MB, posted to `/assistant/chat` with the body pinned in the
//  spec folder's decisions-g5.md (01:54Z), answer shown in the transcript. Off until
//  the route is deployed.
//

import UIKit
import XCTest
@testable import MeridianMotorsCompanion

/// Records each POST and answers with a canned status and body.
final class RecordingOwnerTransport: OwnerAssistantTransport, @unchecked Sendable {
    struct Call { let path: [String]; let json: [String: Any]; let idToken: String }
    private let lock = NSLock()
    private var _calls: [Call] = []
    var status: Int
    var body: Data
    var error: Error?

    init(status: Int = 200, body: String = #"{"result":"ok","sessionId":"s"}"#) {
        self.status = status
        self.body = Data(body.utf8)
    }

    var calls: [Call] { lock.withLock { _calls } }

    func post(path: [String], json: Data, idToken: String) async throws -> (Data, Int) {
        let obj = (try? JSONSerialization.jsonObject(with: json) as? [String: Any]) ?? [:]
        lock.withLock { _calls.append(Call(path: path, json: obj, idToken: idToken)) }
        if let error { throw error }
        return (body, status)
    }
}

final class PhotoQuestionTests: XCTestCase {

    private func image(width: CGFloat, height: CGFloat, noisy: Bool = false) -> UIImage {
        let format = UIGraphicsImageRendererFormat.default()
        format.scale = 1
        return UIGraphicsImageRenderer(size: CGSize(width: width, height: height),
                                       format: format).image { ctx in
            UIColor.systemTeal.setFill()
            ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))
            if noisy {
                var rng = SystemRandomNumberGenerator()
                for _ in 0..<40_000 {
                    UIColor(red: .random(in: 0...1, using: &rng), green: .random(in: 0...1, using: &rng),
                            blue: .random(in: 0...1, using: &rng), alpha: 1).setFill()
                    ctx.fill(CGRect(x: .random(in: 0..<width, using: &rng),
                                    y: .random(in: 0..<height, using: &rng), width: 6, height: 6))
                }
            }
        }
    }

    // MARK: Feature gate

    func testOnNowTheRouteIsDeployed() {
        // Flipped 2026-11-11: /assistant/chat accepts an owner's photo and the guardrail checks
        // images on staging (AVX decisions.md, prompt 413).
        XCTAssertTrue(OwnerAssistantFeatures.photoQuestionsEnabled)
    }

    func testViewOffersPhotoOnlyInAnOwnerSessionWithTheFlagOn() throws {
        let root = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
        let view = try String(contentsOf: root.appendingPathComponent(
            "MeridianMotorsCompanion/Views/AssistantTabView.swift"), encoding: .utf8)
        XCTAssertTrue(view.contains(
            "OwnerAssistantFeatures.photoQuestionsEnabled && isOwnerSession && isSignedIn"))
        XCTAssertTrue(view.contains("if photoQuestionsAvailable {"),
            "The photo button renders only when photo questions are available.")
    }

    // MARK: Resize

    func testTargetSizeFitsTheLongEdge() {
        XCTAssertEqual(OwnerPhotoPrep.targetPixelSize(for: CGSize(width: 4032, height: 3024)),
                       CGSize(width: 1568, height: 1176))
        XCTAssertEqual(OwnerPhotoPrep.targetPixelSize(for: CGSize(width: 3024, height: 4032)),
                       CGSize(width: 1176, height: 1568))
        XCTAssertEqual(OwnerPhotoPrep.targetPixelSize(for: CGSize(width: 800, height: 600)),
                       CGSize(width: 800, height: 600), "Never upscales.")
        XCTAssertEqual(OwnerPhotoPrep.targetPixelSize(for: CGSize(width: 1568, height: 10)),
                       CGSize(width: 1568, height: 10))
    }

    func testJpegIsResizedAndUnderTheCap() throws {
        let data = try OwnerPhotoPrep.jpegData(from: image(width: 4032, height: 3024, noisy: true))
        XCTAssertLessThanOrEqual(data.count, 3_750_000)
        let decoded = try XCTUnwrap(UIImage(data: data))
        XCTAssertEqual(decoded.size.width * decoded.scale, 1568)
        XCTAssertEqual(decoded.size.height * decoded.scale, 1176)
        XCTAssertEqual(Array(data.prefix(2)), [0xFF, 0xD8], "JPEG magic")
    }

    func testCapIsTheSpecValue() {
        XCTAssertEqual(OwnerPhotoPrep.maxDecodedBytes, 3_750_000)
        XCTAssertEqual(OwnerPhotoPrep.maxLongEdge, 1568)
    }

    // MARK: Request

    func testPostsTheImageToAssistantChatWithTheDiscoverBody() async throws {
        let transport = RecordingOwnerTransport(status: 200,
            body: #"{"result":"About 30 inches of cargo depth; it should fit (estimate).","sessionId":"x"}"#)
        let jpeg = try OwnerPhotoPrep.jpegData(from: image(width: 300, height: 200))
        let answer = try await OwnerPhotoQuestionClient(transport: transport).ask(
            question: "Will this fit in my trunk?", jpeg: jpeg, idToken: "id.tok.en",
            sessionId: OwnerPhotoQuestionClient.newSessionId(), tenantId: "meridian",
            tenantSegment: "oem", vehicleId: "MRDN0000000000015",
            tenantDisplayName: "Meridian Motors", distanceUnit: "mi")
        XCTAssertEqual(answer, "About 30 inches of cargo depth; it should fit (estimate).")

        let call = try XCTUnwrap(transport.calls.first)
        XCTAssertEqual(transport.calls.count, 1)
        XCTAssertEqual(call.path, ["assistant", "chat"])
        XCTAssertEqual(call.idToken, "id.tok.en")
        XCTAssertEqual(call.json["prompt"] as? String, "Will this fit in my trunk?")
        XCTAssertEqual(call.json["userText"] as? String, "Will this fit in my trunk?")
        XCTAssertEqual(call.json["tenantId"] as? String, "meridian")
        XCTAssertEqual(call.json["vehicleId"] as? String, "MRDN0000000000015")
        XCTAssertNil(call.json["personaId"], "The Lambda derives the persona from the token.")
        let sid = try XCTUnwrap(call.json["sessionId"] as? String)
        XCTAssertGreaterThanOrEqual(sid.count, 33, "AgentCore session ids are ≥ 33 chars.")
        let img = try XCTUnwrap(call.json["image"] as? [String: Any])
        XCTAssertEqual(img["format"] as? String, "jpeg")
        XCTAssertEqual(Set(img.keys), ["format", "data"], "AVX chat_image.py reads image.format and image.data.")
        XCTAssertEqual(Data(base64Encoded: try XCTUnwrap(img["data"] as? String)), jpeg,
            "The image travels as standard base64 of exactly the prepared JPEG.")
    }

    func testOversizedJpegIsRefusedBeforeAnyPost() async {
        let transport = RecordingOwnerTransport()
        do {
            _ = try await OwnerPhotoQuestionClient(transport: transport).ask(
                question: "q", jpeg: Data(count: 3_750_001), idToken: "t", sessionId: "s",
                tenantId: "meridian", tenantSegment: nil, vehicleId: nil,
                tenantDisplayName: nil, distanceUnit: nil)
            XCTFail("expected tooLarge")
        } catch {
            XCTAssertEqual(error as? OwnerPhotoError, .tooLarge)
        }
        XCTAssertTrue(transport.calls.isEmpty)
    }

    func testNon2xxIsAnError() async {
        let transport = RecordingOwnerTransport(status: 400, body: #"{"error":"image not allowed"}"#)
        do {
            _ = try await OwnerPhotoQuestionClient(transport: transport).ask(
                question: "q", jpeg: Data([0xFF, 0xD8]), idToken: "t", sessionId: "s",
                tenantId: "meridian", tenantSegment: nil, vehicleId: nil,
                tenantDisplayName: nil, distanceUnit: nil)
            XCTFail("expected http(400)")
        } catch {
            XCTAssertEqual(error as? OwnerPhotoError, .http(400))
        }
    }

    func testEmptyQuestionGetsTheDefault() {
        XCTAssertEqual(OwnerPhotoQuestionClient.question(from: "  \n"),
                       OwnerPhotoQuestionClient.defaultQuestion)
        XCTAssertEqual(OwnerPhotoQuestionClient.question(from: " Is this tire worn? "),
                       "Is this tire worn?")
    }

    // MARK: Transcript

    @MainActor
    func testQuestionAndAnswerShowInTheTranscript() {
        let vm = VoiceSessionViewModel(jwtProvider: { nil })
        vm.appendPhotoQuestion("Will this fit in my trunk?")
        vm.appendPhotoAnswer("It should fit (estimate).", sessionId: "own-photo-1")
        XCTAssertEqual(vm.transcript.map(\.role), ["user", "assistant"])
        XCTAssertEqual(vm.transcript.map(\.text),
                       ["Will this fit in my trunk?", "It should fit (estimate)."])
        XCTAssertEqual(vm.transcript.map(\.hasPhoto), [true, false])
        XCTAssertTrue(vm.transcript.allSatisfy { $0.isFinal && !$0.isThinking })
    }

    @MainActor
    func testPhotoAnswerIsRatedUnderItsOwnSession() {
        let vm = VoiceSessionViewModel(jwtProvider: { nil })
        vm.attachBidiSession("vsa-ios-LIVE")
        vm.appendPhotoQuestion("q")
        vm.appendPhotoAnswer("a", sessionId: "own-photo-ABC")
        let answer = vm.transcript[1].id
        XCTAssertEqual(vm.feedbackSessionId(for: answer), "own-photo-ABC",
            "A photo answer came from its own /assistant/chat session, not the voice one.")
    }

    @MainActor
    func testFailureLineCannotBeRated() {
        let vm = VoiceSessionViewModel(jwtProvider: { nil })
        // With a voice session live, every new row is stamped with it; the failure line
        // must still be unratable.
        vm.attachBidiSession("vsa-ios-LIVE")
        vm.appendPhotoAnswer(OwnerPhotoQuestionClient.failureLine, sessionId: nil)
        XCTAssertNil(vm.feedbackSessionId(for: vm.transcript[0].id))
    }

    func testQualityStepsDownToFitThenRefuses() throws {
        let noisy = image(width: 1600, height: 1200, noisy: true)
        let full = try OwnerPhotoPrep.jpegData(from: noisy)
        // One byte under the q=0.8 size: only a lower quality step can fit.
        let smaller = try OwnerPhotoPrep.jpegData(from: noisy, maxBytes: full.count - 1)
        XCTAssertLessThan(smaller.count, full.count)
        XCTAssertThrowsError(try OwnerPhotoPrep.jpegData(from: noisy, maxBytes: 1_000)) {
            XCTAssertEqual($0 as? OwnerPhotoError, .tooLarge)
        }
    }

    func testOrientationIsBakedIn() throws {
        // Raw pixels: left half red, right half blue. Shown with orientation .right
        // (rotated 90° clockwise), the red half is on top.
        let format = UIGraphicsImageRendererFormat.default()
        format.scale = 1
        let base = UIGraphicsImageRenderer(size: CGSize(width: 400, height: 200), format: format).image { ctx in
            UIColor.red.setFill(); ctx.fill(CGRect(x: 0, y: 0, width: 200, height: 200))
            UIColor.blue.setFill(); ctx.fill(CGRect(x: 200, y: 0, width: 200, height: 200))
        }
        let rotated = UIImage(cgImage: try XCTUnwrap(base.cgImage), scale: 1, orientation: .right)
        let decoded = try XCTUnwrap(UIImage(data: try OwnerPhotoPrep.jpegData(from: rotated)))
        XCTAssertEqual(decoded.imageOrientation, .up)
        let cg = try XCTUnwrap(decoded.cgImage)
        XCTAssertEqual(cg.width, 200, "A .right photo is portrait once drawn.")
        XCTAssertEqual(cg.height, 400)
        let top = try pixel(cg, x: 100, y: 100), bottom = try pixel(cg, x: 100, y: 300)
        XCTAssertGreaterThan(top.r, 200); XCTAssertLessThan(top.b, 60)
        XCTAssertGreaterThan(bottom.b, 200); XCTAssertLessThan(bottom.r, 60)
    }

    /// RGBA at (x, y), top-left origin.
    private func pixel(_ cg: CGImage, x: Int, y: Int) throws -> (r: Int, g: Int, b: Int) {
        var px = [UInt8](repeating: 0, count: 4)
        let ctx = try XCTUnwrap(CGContext(data: &px, width: 1, height: 1, bitsPerComponent: 8,
                                          bytesPerRow: 4, space: CGColorSpaceCreateDeviceRGB(),
                                          bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue))
        ctx.draw(cg, in: CGRect(x: -x, y: -(cg.height - 1 - y), width: cg.width, height: cg.height))
        return (Int(px[0]), Int(px[1]), Int(px[2]))
    }

    func testFailureLineNeverCarriesTheError() {
        XCTAssertFalse(OwnerPhotoQuestionClient.failureLine.contains("HTTP"))
    }
}
