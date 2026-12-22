import SwiftUI
import UIKit

/// "Listening for “Hey Meridian”": shown whenever the wake word is listening (PRD M3, App
/// Review 2.5.14). iOS also shows its own orange microphone dot.
struct WakeWordListeningIndicator: View {
    var body: some View {
        HStack(spacing: 6) {
            Image(systemName: "ear")
                .font(.caption.weight(.semibold))
            Text("Listening for “Hey Meridian”")
                .font(.caption.weight(.semibold))
        }
        .foregroundStyle(.white)
        .padding(.horizontal, 12)
        .padding(.vertical, 6)
        .background(Capsule().fill(Color.black.opacity(0.78)))
        .accessibilityElement(children: .combine)
        .accessibilityLabel("Listening for Hey Meridian")
    }
}

/// Draws the indicator in its own window above every sheet and full-screen cover, so it
/// stays visible wherever the owner is in the app while listening. The window ignores
/// touches. `WakeWordController` shows and hides it as `isListening` changes.
@MainActor
final class WakeWordIndicatorWindow: WakeWordIndicatorPresenting {
    private var window: UIWindow?

    /// Whether the window is on screen (for tests and logs).
    var isShowing: Bool { window?.isHidden == false }
    /// The window's level while shown (tests check it sits above the app's windows).
    var windowLevel: UIWindow.Level? { window?.windowLevel }

    func setVisible(_ visible: Bool) {
        if visible {
            guard window == nil, let scene = Self.activeScene() else {
                window?.isHidden = false
                return
            }
            // Bottom centre, above the tab bar and level with the floating mic button (which
            // sits at the right edge): at the top it covered the navigation titles (live check
            // 2026-11-12).
            let host = UIHostingController(rootView:
                VStack { Spacer(); WakeWordListeningIndicator().padding(.bottom, 100) }
                    .frame(maxWidth: .infinity)
            )
            host.view.backgroundColor = .clear
            let w = PassthroughWindow(windowScene: scene)
            w.windowLevel = .alert + 1
            w.rootViewController = host
            w.isUserInteractionEnabled = false
            w.isHidden = false
            window = w
        } else {
            window?.isHidden = true
            window = nil
        }
    }

    private static func activeScene() -> UIWindowScene? {
        let scenes = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }
        return scenes.first { $0.activationState == .foregroundActive } ?? scenes.first
    }

    /// Never takes touches, even if a subview would.
    private final class PassthroughWindow: UIWindow {
        override func hitTest(_ point: CGPoint, with event: UIEvent?) -> UIView? { nil }
    }
}
