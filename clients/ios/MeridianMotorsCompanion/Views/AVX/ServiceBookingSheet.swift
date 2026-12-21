// Owner proactive service (AVX spec 2026-11-12-owner-proactive-service, § F / Group 8).
// Owner repair price (spec 2026-11-13-owner-repair-price, § E / Group 6).
import SwiftUI

// MARK: - ServiceBookingSheetModel

/// View model for the one-tap service booking sheet.
///
/// ## Idempotency guard (spec § F / Decision 6, enforced by tests + mutant)
/// `confirm()` calls `book(rec.findingId)` exactly once per booking attempt.
/// A second call while `.booking` or after `.booked` is a no-op; the guard
/// ensures duplicate taps (network lag, double-tap) cannot double-book.
///
/// ## State machine
/// `.idle` → `.booking` → `.booked(text:)` on 200
///                      → `.refused(text:)` on 409
///                      → `.failed(text:)` on 502/503 or thrown error
///
/// `.refused` and `.failed` permit a retry via another `confirm()` call.
@Observable @MainActor
final class ServiceBookingSheetModel: Identifiable {

    // MARK: State

    enum BookingState: Equatable {
        case idle
        case booking
        case booked(text: String)
        case refused(text: String)
        case failed(text: String)
    }

    // MARK: Properties

    let rec: ServiceRecommendation
    private let book: (String) async throws -> BookRecommendationResult
    private(set) var state: BookingState = .idle

    /// `Identifiable` conformance for `.sheet(item:)`.
    var id: String { rec.findingId }

    // MARK: Init

    init(rec: ServiceRecommendation,
         book: @escaping (String) async throws -> BookRecommendationResult) {
        self.rec = rec
        self.book = book
    }

    // MARK: - confirm()

    /// Attempts to book the recommendation.
    ///
    /// Idempotent: a second call while `.booking` or after `.booked` is a no-op.
    /// The `book` closure is called with `rec.findingId` exactly once per attempt.
    func confirm() {
        // Idempotency guard: block duplicate calls while in-flight or already done.
        switch state {
        case .booking, .booked:
            return
        default:
            break
        }
        state = .booking
        Task { [weak self] in
            await self?._performBooking()
        }
    }

    // MARK: - Private async body

    private func _performBooking() async {
        do {
            let result = try await book(rec.findingId)
            switch result {
            case .booked(_, _, let dealerName, let slot, _):
                // CORRECTNESS: use the response's dealerName and slot,
                // NOT rec.dealerName / rec.slotLabel — the server is authoritative.
                // Mutant: use rec.dealerName → booked-text test fails.
                state = .booked(text: "Booked at \(dealerName) for \(slot).")
            case .refused(let refusal):
                // CORRECTNESS: use refusal.message, not a fixed string.
                // Mutant: replace with "Booking failed." → refused-text test fails.
                state = .refused(text: refusal.message)
            case .unavailable:
                state = .failed(
                    text: "The dealer's system isn't answering. Try again in a few minutes."
                )
            }
        } catch {
            state = .failed(text: "We couldn't book this visit. Try again later.")
        }
    }
}

// MARK: - ServiceBookingSheetModel helpers

extension ServiceBookingSheetModel {
    /// Text to display below the "Confirm booking" button, or `nil` in `.idle`/`.booking`.
    var stateText: String? {
        switch state {
        case .idle, .booking:
            return nil
        case .booked(let text), .refused(let text), .failed(let text):
            return text
        }
    }

    /// Whether the "Confirm booking" button should be disabled.
    /// Disabled while in-flight (`.booking`) or once successfully booked (`.booked`).
    var confirmDisabled: Bool {
        switch state {
        case .booking, .booked:
            return true
        default:
            return false
        }
    }
}

// MARK: - ServiceBookingSheet

/// Sheet for confirming a one-tap service booking.
///
/// Shows dealer name, appointment time, repair description, optional coverage
/// sentence, a "Confirm booking" button, and state feedback text.
///
/// The model is `@Observable`, so the view re-renders automatically when
/// `model.state` changes (spinner during booking, result text on completion).
struct ServiceBookingSheet: View {
    let model: ServiceBookingSheetModel
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            List {
                // Visit details
                Section {
                    LabeledContent("Dealer", value: model.rec.dealerName)
                        .accessibilityIdentifier("booking-dealer")
                    LabeledContent("Time", value: model.rec.slotLabel)
                        .accessibilityIdentifier("booking-slot")
                    LabeledContent("Service", value: model.rec.repairWords)
                        .accessibilityIdentifier("booking-repair")
                    // Coverage sentence when present (spec § D / § F)
                    if let coverage = model.rec.coverageSentence {
                        Text(coverage)
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                            .accessibilityIdentifier("booking-coverage")
                    }
                    // Estimate sentence and disclosure when present (spec § E / Group 6).
                    // Shown above "Confirm booking", text from the Finding only.
                    if let sentence = model.rec.estimateSentence {
                        Text(sentence)
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                            .accessibilityIdentifier("booking-estimate")
                        if let disclosure = model.rec.estimateDisclosure {
                            Text(disclosure)
                                .font(.footnote)
                                .foregroundStyle(.secondary)
                                .accessibilityIdentifier("booking-estimate-disclosure")
                        }
                    }
                }

                // Confirm button
                Section {
                    Button {
                        model.confirm()
                    } label: {
                        HStack {
                            Text("Confirm booking")
                                .bold()
                            Spacer()
                            if case .booking = model.state {
                                ProgressView()
                                    .controlSize(.small)
                            }
                        }
                    }
                    .disabled(model.confirmDisabled)
                    .accessibilityIdentifier("booking-confirm-btn")
                }

                // State feedback (booked / refused / failed)
                if let text = model.stateText {
                    Section {
                        Text(text)
                            .font(.footnote)
                            .accessibilityIdentifier("booking-state-text")
                    }
                }
            }
            .navigationTitle("Book Service")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Close") { dismiss() }
                }
            }
        }
        .presentationDetents([.medium, .large])
    }
}
