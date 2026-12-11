import AppIntents
import Foundation

/// "Hey Siri, ask Meridian": opens the app into a listening voice session (PRD M5).
///
/// Works from the lock screen once the owner unlocks (an intent that opens the app asks for
/// that). It goes through the same `WakeWordRouter` request as the wake word, so the
/// Assistant opens exactly as the floating mic button opens it, then starts listening. It
/// doesn't depend on the "Hey Meridian" setting: asking Siri is an explicit request.
///
/// `openAppWhenRun` is deprecated in iOS 26 in favour of `supportedModes`, which needs
/// iOS 26; the deployment target is iOS 18 (clients/ios/docs/tech.md).
struct AskMeridianIntent: AppIntent {
    static let title: LocalizedStringResource = "Ask Meridian"
    static let description = IntentDescription("Opens the Meridian assistant, ready to listen.")
    static let openAppWhenRun = true

    @MainActor
    func perform() async throws -> some IntentResult {
        WakeWordRouter.shared.requestListen(source: .siri)
        return .result()
    }
}

/// Siri phrases for `AskMeridianIntent`. Each must contain the app's name; the bundle's
/// display name is "Meridian", so the first reads "Ask Meridian".
struct MeridianShortcuts: AppShortcutsProvider {
    static var appShortcuts: [AppShortcut] {
        AppShortcut(
            intent: AskMeridianIntent(),
            phrases: [
                "Ask \(.applicationName)",
                "Talk to \(.applicationName)",
                "Open \(.applicationName) assistant",
            ],
            shortTitle: "Ask Meridian",
            systemImageName: "waveform"
        )
    }
}
