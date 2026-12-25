import Foundation
import Observation

/// Where an "open the Assistant listening" request came from.
enum ListenRequestSource: String, Equatable {
    /// The on-device detector heard "Hey Meridian".
    case wakeWord
    /// Siri / Shortcuts ran `AskMeridianIntent`.
    case siri
}

/// One request to open the Assistant and start listening, as the mic button would.
struct ListenRequest: Equatable {
    let id: UUID
    let source: ListenRequestSource
    let createdAt: Date
}

/// Single-shot hand-off from the wake word and the Siri intent to `MainTabView`, which
/// presents the Assistant cover with `startListening`.
///
/// A request is consumed once. One older than `maxAge(for:)` is dropped instead of acted on:
/// a Siri request made before sign-in shouldn't open a listening session minutes later.
/// `AppSession.signOut()` clears it, so one user's request never reaches the next user's
/// session (security review cycle 1 W1).
@MainActor
@Observable
final class WakeWordRouter {
    static let shared = WakeWordRouter()

    /// Seconds a request stays actionable. A wake is consumed as soon as it is posted. A Siri
    /// request from a locked phone can find the app signed out (every launch starts signed
    /// out) and waits for the owner's sign-in, so it gets the shorter life (security review
    /// cycle 1 S6).
    nonisolated static func maxAge(for source: ListenRequestSource) -> TimeInterval {
        switch source {
        case .wakeWord: return 120
        case .siri: return 60
        }
    }

    private(set) var pending: ListenRequest?

    private let now: () -> Date

    init(now: @escaping () -> Date = { Date() }) {
        self.now = now
    }

    /// Ask for the Assistant to open listening. A newer request replaces an unconsumed one.
    func requestListen(source: ListenRequestSource) {
        pending = ListenRequest(id: UUID(), source: source, createdAt: now())
        NSLog("👂 WAKE: listen request source=%@", source.rawValue)
    }

    /// Take the pending request, if any and still fresh. Always clears it.
    func consume() -> ListenRequest? {
        defer { pending = nil }
        guard let request = pending else { return nil }
        guard now().timeIntervalSince(request.createdAt) <= Self.maxAge(for: request.source) else {
            NSLog("👂 WAKE: dropped stale listen request source=%@", request.source.rawValue)
            return nil
        }
        return request
    }

    /// Drop any pending request without acting on it. Called by `AppSession.signOut()`.
    func clear() {
        if let request = pending {
            NSLog("👂 WAKE: cleared listen request source=%@", request.source.rawValue)
        }
        pending = nil
    }

    /// Whether `MainTabView` should present the Assistant for a request. When the cover is
    /// already up, a voice session is running (or a P0 alert opened it): the request is
    /// dropped rather than replacing that presentation (PRD M4).
    nonisolated static func shouldPresent(for request: ListenRequest?, assistantPresented: Bool) -> Bool {
        request != nil && !assistantPresented
    }
}
