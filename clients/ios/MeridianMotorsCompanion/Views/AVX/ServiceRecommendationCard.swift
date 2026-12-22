// Owner proactive service (AVX spec 2026-11-12-owner-proactive-service, § F / Group 8).
// Owner repair price (spec 2026-11-13-owner-repair-price, § E / Group 6).
import SwiftUI

// MARK: - ServiceRecommendationCard

/// Card for a `concierge.service` service recommendation.
///
/// Renders `rec.headline` and `rec.dealerSentence` verbatim — no truncation, no
/// rewording. See spec § D (approved text) and § F (card spec).
///
/// When `rec.estimateSentence` is non-nil, also renders the estimate sentence and
/// disclosure (spec § E). The "See what's in it" button appears only when
/// `rec.estimateItemised` is non-empty; it opens `RepairEstimateBreakdownView`.
/// Text comes from the Finding only — the phone never formats a number (spec § E).
///
/// Card styling mirrors `AVXFindingCard` (secondary-grouped background,
/// 12-pt corner radius, .padding()).
struct ServiceRecommendationCard: View {
    let rec: ServiceRecommendation
    var onBook: () -> Void
    var onAsk: () -> Void
    var onNotNow: () -> Void
    @State private var showBreakdown = false

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            // Kind badge — mirrors AVXFindingCard.kindBadge style
            HStack(spacing: 4) {
                Image(systemName: "wrench.and.screwdriver")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                Text("Service")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }

            // Headline verbatim (§ D)
            Text(rec.headline)
                .font(.subheadline.bold())
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("service-rec-headline-\(rec.findingId)")

            // Dealer sentence verbatim (§ D)
            Text(rec.dealerSentence)
                .font(.body)
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("service-rec-dealer-\(rec.findingId)")

            // Estimate sentence and disclosure (spec § E / Group 6).
            // Shown only when estimateSentence is non-nil (which guarantees
            // estimateDisclosure is also non-nil — they are set together in
            // ServiceRecommendation.extractEstimate).
            if let sentence = rec.estimateSentence {
                Text(sentence)
                    .font(.body)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("service-rec-estimate")
                if let disclosure = rec.estimateDisclosure {
                    Text(disclosure)
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("service-rec-estimate-disclosure")
                }
                if let itemised = rec.estimateItemised, !itemised.isEmpty {
                    Button("See what's in it") {
                        showBreakdown = true
                    }
                    .font(.caption)
                    .buttonStyle(.borderless)
                    .accessibilityIdentifier("service-rec-estimate-breakdown-btn")
                }
            }

            Divider()

            // Action buttons
            HStack(spacing: 8) {
                Button {
                    onBook()
                } label: {
                    Label("Book", systemImage: "calendar.badge.plus")
                        .font(.caption.bold())
                }
                .buttonStyle(.borderless)
                .accessibilityIdentifier("service-rec-book-\(rec.findingId)")

                Button {
                    onAsk()
                } label: {
                    Label("How urgent is this?", systemImage: "bubble.left.and.bubble.right")
                        .font(.caption)
                }
                .buttonStyle(.borderless)
                .accessibilityIdentifier("service-rec-ask-\(rec.findingId)")

                Spacer()

                Button {
                    onNotNow()
                } label: {
                    Label("Not now", systemImage: "xmark.circle")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                .buttonStyle(.borderless)
                .accessibilityIdentifier("service-rec-not-now-\(rec.findingId)")
            }
        }
        .padding()
        .background(
            RoundedRectangle(cornerRadius: 12)
                .fill(Color(.secondarySystemGroupedBackground))
        )
        .accessibilityElement(children: .contain)
        .sheet(isPresented: $showBreakdown) {
            if let itemised = rec.estimateItemised,
               let disclosure = rec.estimateDisclosure {
                RepairEstimateBreakdownView(itemised: itemised, disclosure: disclosure)
            }
        }
    }
}

// MARK: - RepairEstimateBreakdownView

/// Sheet listing the itemised breakdown lines and the disclosure for a repair estimate.
///
/// Text comes from the Finding's stored sentences (spec § E / § F). The phone never
/// formats a number — all strings are pre-formatted by the server.
struct RepairEstimateBreakdownView: View {
    let itemised: [String]
    let disclosure: String
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            List {
                Section {
                    ForEach(Array(itemised.enumerated()), id: \.offset) { _, item in
                        Text(item)
                            .font(.body)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                Section {
                    Text(disclosure)
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            .navigationTitle("What's included")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
        }
        .presentationDetents([.medium, .large])
    }
}
