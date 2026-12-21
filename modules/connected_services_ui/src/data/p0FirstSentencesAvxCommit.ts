/**
 * AVX commit that `p0FirstSentences.json` was copied from (critical events spec S3).
 *
 * The UI labels the instruction text with it, and `p0FirstSentences.avx-commit` (read by
 * `scripts/check-p0-sentence-copies.sh`) must hold the same value: the parity test in
 * `CriticalEventDetailView.test.tsx` imports this constant and compares it with that file.
 */
export const AVX_COMMIT = "27357f32";
