import Foundation
import Observation
import UIKit

// Owner assistant Should Haves, iOS side (AVX spec 2026-11-10-oem-owner-assistant
// Tasks 5.3 and 5.4). Wire shapes: the spec folder's `decisions-g5.md`, 01:54Z entry.
// Both features stay off (`OwnerAssistantFeatures`) until the routes are deployed.

/// One authenticated JSON POST to the AVX REST API. A seam so tests see the exact
/// request without a network.
protocol OwnerAssistantTransport: Sendable {
    /// Returns the response body and HTTP status.
    func post(path: [String], json: Data, idToken: String) async throws -> (Data, Int)
}

struct URLSessionOwnerAssistantTransport: OwnerAssistantTransport {
    var baseURL: URL = VSAConfig.restApiUrl
    var timeout: TimeInterval = 30

    func post(path: [String], json: Data, idToken: String) async throws -> (Data, Int) {
        var url = baseURL
        for p in path { url = url.appendingPathComponent(p) }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("Bearer \(idToken)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.timeoutInterval = timeout
        request.httpBody = json
        let (data, resp) = try await URLSession.shared.data(for: request)
        guard let http = resp as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        return (data, http.statusCode)
    }
}

// MARK: - Photo questions (Task 5.3)

enum OwnerPhotoError: Error, Equatable {
    case unreadableImage
    case tooLarge
    case http(Int)
    case badResponse
}

/// Prepares a picked or taken photo for `/assistant/chat`.
enum OwnerPhotoPrep {
    /// The model's recommended long edge; larger images are resized down by the model
    /// service anyway, so sending more only costs upload time.
    static let maxLongEdge: CGFloat = 1568
    /// The route's decoded-size cap (spec § E).
    static let maxDecodedBytes = 3_750_000
    /// Tried in order until the JPEG fits under `maxDecodedBytes`.
    static let jpegQualities: [CGFloat] = [0.8, 0.6, 0.4, 0.25]

    /// Pixel size after fitting the long edge to `maxLongEdge` (never upscales).
    static func targetPixelSize(for pixelSize: CGSize) -> CGSize {
        let long = max(pixelSize.width, pixelSize.height)
        guard long > maxLongEdge, long > 0 else {
            return CGSize(width: pixelSize.width.rounded(), height: pixelSize.height.rounded())
        }
        let scale = maxLongEdge / long
        return CGSize(width: (pixelSize.width * scale).rounded(.down),
                      height: (pixelSize.height * scale).rounded(.down))
    }

    /// JPEG bytes, long edge ≤ 1568 px, ≤ `maxBytes` (3.75 MB), orientation baked in.
    /// Lowers the JPEG quality step by step until it fits, else throws `tooLarge`.
    static func jpegData(from image: UIImage, maxBytes: Int = maxDecodedBytes) throws -> Data {
        let pixels = CGSize(width: image.size.width * image.scale,
                            height: image.size.height * image.scale)
        guard pixels.width >= 1, pixels.height >= 1 else { throw OwnerPhotoError.unreadableImage }
        let target = targetPixelSize(for: pixels)
        let format = UIGraphicsImageRendererFormat.default()
        format.scale = 1
        format.opaque = true
        let resized = UIGraphicsImageRenderer(size: target, format: format).image { _ in
            image.draw(in: CGRect(origin: .zero, size: target))
        }
        for q in jpegQualities {
            if let data = resized.jpegData(compressionQuality: q), data.count <= maxBytes {
                return data
            }
        }
        throw OwnerPhotoError.tooLarge
    }
}

/// `POST /assistant/chat` body for a photo question: the Discover body plus `image`.
/// No `personaId`: the Lambda derives `vehicle_owner` from the token's group.
struct OwnerPhotoQuestionRequest: Encodable {
    struct Image: Encodable, Equatable {
        let format: String
        /// Standard base64 of the JPEG. The key is `data`: AVX `lambdas/api-assistant-chat/chat_image.py`
        /// reads `image.data` and answers 400 `image_invalid` for any other shape.
        let data: String
    }
    let prompt: String
    let userText: String
    let sessionId: String
    let tenantId: String
    let tenantSegment: String?
    let vehicleId: String?
    let tenantDisplayName: String?
    let distanceUnit: String?
    let image: Image
}

struct OwnerPhotoQuestionClient {
    var transport: any OwnerAssistantTransport = URLSessionOwnerAssistantTransport()

    /// Question sent when the owner attaches a photo without typing one.
    static let defaultQuestion = "What can you tell me from this photo?"

    /// Text-runtime session ids must be ≥ 33 chars (AgentCore); "own-photo-" + UUID = 46.
    static func newSessionId() -> String { "own-photo-\(UUID().uuidString)" }

    static func question(from typed: String) -> String {
        let t = typed.trimmingCharacters(in: .whitespacesAndNewlines)
        return t.isEmpty ? defaultQuestion : t
    }

    func ask(question: String, jpeg: Data, idToken: String, sessionId: String,
             tenantId: String, tenantSegment: String?, vehicleId: String?,
             tenantDisplayName: String?, distanceUnit: String?) async throws -> String {
        guard jpeg.count <= OwnerPhotoPrep.maxDecodedBytes else { throw OwnerPhotoError.tooLarge }
        let body = OwnerPhotoQuestionRequest(
            prompt: question, userText: question, sessionId: sessionId,
            tenantId: tenantId, tenantSegment: tenantSegment, vehicleId: vehicleId,
            tenantDisplayName: tenantDisplayName, distanceUnit: distanceUnit,
            image: .init(format: "jpeg", data: jpeg.base64EncodedString()))
        let (data, status) = try await transport.post(
            path: ["assistant", "chat"], json: try JSONEncoder().encode(body), idToken: idToken)
        guard (200..<300).contains(status) else { throw OwnerPhotoError.http(status) }
        guard let reply = try? JSONDecoder().decode(AssistantChatResponse.self, from: data)
        else { throw OwnerPhotoError.badResponse }
        return reply.message
    }

    /// The transcript line when a photo question fails. Never the raw error.
    static let failureLine = "I couldn't look at that photo just now. Try again in a moment."
}

// MARK: - Answer feedback (Task 5.4)

struct AnswerFeedbackRequest: Encodable, Equatable {
    let sessionId: String
    let turnId: String
    let rating: String
}

/// Thumbs up/down per assistant answer. Each answer posts at most once while a post is
/// in flight or has succeeded; a failed post can be retried.
@MainActor
@Observable
final class AnswerFeedbackStore {
    enum Rating: String { case up, down }
    enum Status: Equatable {
        case sending(Rating)
        case saved(Rating)
        case failed(Rating)
    }

    private(set) var status: [UUID: Status] = [:]
    @ObservationIgnored private let transport: any OwnerAssistantTransport

    init(transport: any OwnerAssistantTransport = URLSessionOwnerAssistantTransport()) {
        self.transport = transport
    }

    /// True when the buttons for this answer take a tap.
    func canRate(_ answerId: UUID) -> Bool {
        switch status[answerId] {
        case nil, .failed: return true
        case .sending, .saved: return false
        }
    }

    /// Posts the rating unless one is in flight or already saved for this answer.
    func rate(_ answerId: UUID, _ rating: Rating, sessionId: String?, idToken: String?) async {
        guard canRate(answerId) else { return }
        guard let sessionId, !sessionId.isEmpty, let idToken, !idToken.isEmpty else {
            status[answerId] = .failed(rating)
            return
        }
        status[answerId] = .sending(rating)
        let body = AnswerFeedbackRequest(sessionId: sessionId, turnId: answerId.uuidString,
                                         rating: rating.rawValue)
        do {
            let (_, code) = try await transport.post(
                path: ["assistant", "feedback"], json: try JSONEncoder().encode(body),
                idToken: idToken)
            status[answerId] = (200..<300).contains(code) ? .saved(rating) : .failed(rating)
        } catch {
            status[answerId] = .failed(rating)
        }
        NSLog("👍 FEEDBACK: answer rated=%@ result=%@", rating.rawValue,
              String(describing: status[answerId].map { "\($0)" } ?? "-"))
    }
}
