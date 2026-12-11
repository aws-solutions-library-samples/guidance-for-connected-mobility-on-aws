import PhotosUI
import SwiftUI
import UIKit

// Owner assistant controls for the typed chat (AVX spec 2026-11-10-oem-owner-assistant
// Tasks 5.3 and 5.4). Shown only in an owner session with the feature on; see
// `OwnerAssistantFeatures`.

/// Photo button: choose from the library, or take one when the device has a camera.
struct OwnerPhotoAttachButton: View {
    @Binding var pendingPhoto: UIImage?
    let disabled: Bool
    let tint: Color

    @State private var pickerItem: PhotosPickerItem?
    @State private var showLibrary = false
    @State private var showCamera = false

    var body: some View {
        Menu {
            Button {
                showLibrary = true
            } label: {
                Label("Choose photo", systemImage: "photo.on.rectangle")
            }
            if UIImagePickerController.isSourceTypeAvailable(.camera) {
                Button {
                    showCamera = true
                } label: {
                    Label("Take photo", systemImage: "camera")
                }
            }
        } label: {
            Image(systemName: "camera.fill")
                .foregroundStyle(disabled ? Color.gray : tint)
                .frame(width: 36, height: 44)
        }
        .disabled(disabled)
        .accessibilityLabel("Add a photo")
        .accessibilityIdentifier("ownerPhotoButton")
        .photosPicker(isPresented: $showLibrary, selection: $pickerItem, matching: .images)
        .onChange(of: pickerItem) { _, item in
            guard let item else { return }
            Task {
                if let data = try? await item.loadTransferable(type: Data.self),
                   let image = UIImage(data: data) {
                    await MainActor.run { pendingPhoto = image }
                }
                await MainActor.run { pickerItem = nil }
            }
        }
        .fullScreenCover(isPresented: $showCamera) {
            CameraPicker { image in
                pendingPhoto = image
                showCamera = false
            } onCancel: {
                showCamera = false
            }
            .ignoresSafeArea()
        }
    }
}

/// The attached photo above the text field, with a remove button.
struct PendingPhotoChip: View {
    let image: UIImage
    let onRemove: () -> Void

    var body: some View {
        HStack(spacing: 8) {
            Image(uiImage: image)
                .resizable()
                .scaledToFill()
                .frame(width: 44, height: 44)
                .clipShape(RoundedRectangle(cornerRadius: 8))
            Text("Photo attached")
                .font(.caption)
                .foregroundStyle(.secondary)
            Spacer()
            Button(action: onRemove) {
                Image(systemName: "xmark.circle.fill").foregroundStyle(.secondary)
            }
            .accessibilityLabel("Remove photo")
        }
        .accessibilityIdentifier("ownerPendingPhoto")
    }
}

/// Thumbs up/down under one assistant answer. Shows the saved choice; a failed save
/// says so and takes another tap.
struct AnswerThumbsRow: View {
    let status: AnswerFeedbackStore.Status?
    let canRate: Bool
    let onRate: (AnswerFeedbackStore.Rating) -> Void

    var body: some View {
        HStack(spacing: 14) {
            thumb(.up, symbol: "hand.thumbsup")
            thumb(.down, symbol: "hand.thumbsdown")
            if case .failed = status {
                Text("Not saved, tap to retry")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            } else if case .saved = status {
                Text("Thanks")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            }
            Spacer()
        }
        .padding(.leading, 4)
        .accessibilityIdentifier("answerThumbsRow")
    }

    private func chosen(_ r: AnswerFeedbackStore.Rating) -> Bool {
        switch status {
        case .sending(let c), .saved(let c): return c == r
        default: return false
        }
    }

    private func thumb(_ r: AnswerFeedbackStore.Rating, symbol: String) -> some View {
        Button {
            onRate(r)
        } label: {
            Image(systemName: chosen(r) ? symbol + ".fill" : symbol)
                .font(.caption)
                .foregroundStyle(chosen(r) ? Color.accentColor : Color.secondary)
        }
        .buttonStyle(.plain)
        .disabled(!canRate)
        .accessibilityLabel(r == .up ? "Good answer" : "Bad answer")
    }
}

/// System camera, for "Take photo". Needs `NSCameraUsageDescription`.
struct CameraPicker: UIViewControllerRepresentable {
    let onImage: (UIImage) -> Void
    let onCancel: () -> Void

    func makeUIViewController(context: Context) -> UIImagePickerController {
        let picker = UIImagePickerController()
        picker.sourceType = .camera
        picker.delegate = context.coordinator
        return picker
    }

    func updateUIViewController(_ uiViewController: UIImagePickerController, context: Context) {}

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    final class Coordinator: NSObject, UIImagePickerControllerDelegate, UINavigationControllerDelegate {
        let parent: CameraPicker
        init(_ parent: CameraPicker) { self.parent = parent }

        func imagePickerController(_ picker: UIImagePickerController,
                                   didFinishPickingMediaWithInfo info: [UIImagePickerController.InfoKey: Any]) {
            if let image = info[.originalImage] as? UIImage {
                parent.onImage(image)
            } else {
                parent.onCancel()
            }
        }

        func imagePickerControllerDidCancel(_ picker: UIImagePickerController) {
            parent.onCancel()
        }
    }
}
