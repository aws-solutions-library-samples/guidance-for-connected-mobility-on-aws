package com.cms.telemetry;

import java.util.Set;

/**
 * Pure, clock-free reconciler that derives per-car campaign sync status
 * from a single FWE check-in (spec §D7).
 *
 * <h3>Status rules (evaluated in order)</h3>
 * <ol>
 *   <li><b>NOT_SENT</b> – {@code notSentReason} is non-null: processor refused to send this row.
 *       The held document ID (if any) is still recorded as {@code carSyncId}.</li>
 *   <li><b>HEALTHY</b> – {@code documents} contains the row's current scheme ID <em>and</em>
 *       the manifest sync ID.  Both must be present; the scheme alone is not enough.</li>
 *   <li><b>OUTDATED</b> – {@code documents} contains a document whose base name equals the
 *       campaign name but whose full ID differs from the current scheme ID (this includes
 *       the bare legacy name, e.g. {@code "my-campaign"} with no {@code @}).</li>
 *   <li><b>PENDING</b> – scheme ID is held but its manifest ID is not yet active
 *       ({@code documents} contains the scheme ID but not the manifest ID); OR the scheme
 *       ID is not held at all and {@code checkInsSinceLastPublish < 3}.</li>
 *   <li><b>MISSING</b> – none of the above: no version held and
 *       {@code checkInsSinceLastPublish >= 3}.</li>
 * </ol>
 *
 * <h3>Held document selection</h3>
 * When multiple documents share the campaign base name, the reconciler prefers
 * the current scheme ID.  If the current ID is absent it picks the
 * lexicographically greatest other document that shares the base name.
 *
 * <h3>carSyncSince</h3>
 * Remains unchanged while the recorded {@code carSyncId} is unchanged; is set
 * to {@code now} when the held ID changes (including from null to a first value).
 */
public final class CheckinReconciler {

    /** Status values mirroring spec §D7. */
    public enum Status {
        HEALTHY, OUTDATED, PENDING, MISSING, NOT_SENT
    }

    /**
     * Immutable per-car state produced (and consumed as previous state) by
     * {@link #reconcile}.
     */
    public static final class CarState {
        public final Status status;
        /** The document ID held by the car for this campaign, or {@code null} if none. */
        public final String carSyncId;
        /** Epoch-ms timestamp of when {@code carSyncId} was first observed. */
        public final long carSyncSince;
        /** Human-readable reason for PENDING / NOT_SENT; {@code null} otherwise. */
        public final String syncReason;

        public CarState(Status status, String carSyncId, long carSyncSince, String syncReason) {
            this.status = status;
            this.carSyncId = carSyncId;
            this.carSyncSince = carSyncSince;
            this.syncReason = syncReason;
        }
    }

    /** Result of a single reconcile call. */
    public static final class ReconcileResult {
        public final CarState state;
        /**
         * {@code true} when status, carSyncId or syncReason differ from the
         * previous state (or when there was no previous state).
         */
        public final boolean changed;

        public ReconcileResult(CarState state, boolean changed) {
            this.state = state;
            this.changed = changed;
        }
    }

    private CheckinReconciler() {}

    /**
     * Reconciles one (campaign row, car) pair against the latest check-in.
     *
     * @param documents              document IDs reported in the car's check-in
     * @param manifestSyncId         the manifest sync ID CMS sends (e.g. {@code "cms-fleet-v3@d709385d19c5"})
     * @param campaignName           campaign name (base name without {@code @hash})
     * @param currentSchemeSyncId    scheme sync ID on the row ({@code null} when not yet assigned)
     * @param notSentReason          non-null when the processor refused to send this row
     * @param previous               previous per-car state; {@code null} on first observation
     * @param checkInsSinceLastPublish check-ins received since the last publish to this car
     * @param now                    current epoch-ms (injected; never read from the system clock)
     * @return new state plus a {@code changed} flag
     */
    public static ReconcileResult reconcile(
            Set<String> documents,
            String manifestSyncId,
            String campaignName,
            String currentSchemeSyncId,
            String notSentReason,
            CarState previous,
            int checkInsSinceLastPublish,
            long now) {

        // ── 1. NOT_SENT ───────────────────────────────────────────────────────
        if (notSentReason != null) {
            // Record the held version (if any) even when NOT_SENT.
            String held = findHeldId(documents, campaignName, currentSchemeSyncId);
            long since = computeSince(previous, held, now);
            CarState next = new CarState(Status.NOT_SENT, held, since, notSentReason);
            return new ReconcileResult(next, changed(previous, next));
        }

        // ── 2. HEALTHY ────────────────────────────────────────────────────────
        // Both the current scheme ID AND the manifest sync ID must be present.
        if (currentSchemeSyncId != null
                && documents.contains(currentSchemeSyncId)
                && documents.contains(manifestSyncId)) {
            long since = computeSince(previous, currentSchemeSyncId, now);
            CarState next = new CarState(Status.HEALTHY, currentSchemeSyncId, since, null);
            return new ReconcileResult(next, changed(previous, next));
        }

        // ── 3. OUTDATED ───────────────────────────────────────────────────────
        // A document whose base name equals the campaign name but whose full ID
        // differs from the current scheme ID (includes bare legacy names).
        String outdatedId = findOutdatedId(documents, campaignName, currentSchemeSyncId);
        if (outdatedId != null) {
            long since = computeSince(previous, outdatedId, now);
            CarState next = new CarState(Status.OUTDATED, outdatedId, since, null);
            return new ReconcileResult(next, changed(previous, next));
        }

        // ── 4. PENDING ────────────────────────────────────────────────────────
        // Scheme is held but its manifest is absent (manifest activation pending).
        if (currentSchemeSyncId != null && documents.contains(currentSchemeSyncId)) {
            String reason = "decoder manifest not active on car";
            long since = computeSince(previous, currentSchemeSyncId, now);
            CarState next = new CarState(Status.PENDING, currentSchemeSyncId, since, reason);
            return new ReconcileResult(next, changed(previous, next));
        }
        // No version held yet and not enough check-ins to call it MISSING.
        if (checkInsSinceLastPublish < 3) {
            long since = computeSince(previous, null, now);
            CarState next = new CarState(Status.PENDING, null, since, "sent, not yet in a check-in");
            return new ReconcileResult(next, changed(previous, next));
        }

        // ── 5. MISSING ────────────────────────────────────────────────────────
        long since = computeSince(previous, null, now);
        // Stable text: a reason that embedded the growing count would report changed=true on every check-in.
        CarState next = new CarState(Status.MISSING, null, since, "car checked in 3 or more times without it");
        return new ReconcileResult(next, changed(previous, next));
    }

    // ── Internal helpers ──────────────────────────────────────────────────────

    /**
     * Finds the best held document for the campaign: prefers {@code currentSchemeSyncId}
     * if present; otherwise picks the lexicographically greatest other document whose
     * base name matches {@code campaignName}.
     */
    private static String findHeldId(Set<String> documents,
                                      String campaignName,
                                      String currentSchemeSyncId) {
        if (currentSchemeSyncId != null && documents.contains(currentSchemeSyncId)) {
            return currentSchemeSyncId;
        }
        return findOutdatedId(documents, campaignName, currentSchemeSyncId);
    }

    /**
     * Returns the lexicographically greatest document whose base name equals
     * {@code campaignName} and whose full ID is not {@code currentSchemeSyncId}.
     * Returns {@code null} if no such document exists.
     */
    private static String findOutdatedId(Set<String> documents,
                                          String campaignName,
                                          String currentSchemeSyncId) {
        String best = null;
        for (String doc : documents) {
            if (!campaignName.equals(SyncIds.baseName(doc))) {
                continue; // different campaign
            }
            // A bare legacy name (no @) has baseName == itself, so it matches here.
            // The current scheme ID was already checked in HEALTHY; any other is OUTDATED.
            if (doc.equals(currentSchemeSyncId)) {
                continue; // the current version — only relevant for HEALTHY
            }
            if (best == null || doc.compareTo(best) > 0) {
                best = doc;
            }
        }
        return best;
    }

    /**
     * Keeps {@code carSyncSince} stable while the held ID is unchanged;
     * resets it to {@code now} when the held ID changes.
     */
    private static long computeSince(CarState previous, String newHeldId, long now) {
        if (previous == null) {
            return now;
        }
        // null-safe equality check
        boolean sameId = (previous.carSyncId == null)
                ? (newHeldId == null)
                : previous.carSyncId.equals(newHeldId);
        return sameId ? previous.carSyncSince : now;
    }

    /**
     * Returns {@code true} when status, carSyncId, or syncReason differ from
     * the previous state (or when there was no previous state).
     */
    private static boolean changed(CarState previous, CarState next) {
        if (previous == null) return true;
        if (previous.status != next.status) return true;
        if (!java.util.Objects.equals(previous.carSyncId, next.carSyncId)) return true;
        if (!java.util.Objects.equals(previous.syncReason, next.syncReason)) return true;
        return false;
    }
}
