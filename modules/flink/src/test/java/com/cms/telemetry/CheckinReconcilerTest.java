package com.cms.telemetry;

import com.cms.telemetry.CheckinReconciler.CarState;
import com.cms.telemetry.CheckinReconciler.ReconcileResult;
import com.cms.telemetry.CheckinReconciler.Status;
import org.junit.Test;

import java.util.Collections;
import java.util.HashSet;
import java.util.Set;
import java.util.Arrays;

import static org.junit.Assert.*;

/**
 * Tests for {@link CheckinReconciler}.
 *
 * Covers all five status branches (§D7) plus:
 *  - carSyncSince stability
 *  - changed flag
 *  - legacy bare-name OUTDATED
 *  - multiple same-base documents: best-pick logic
 *  - NOT_SENT still records held version
 *  - PENDING threshold (< 3 vs >= 3)
 */
public class CheckinReconcilerTest {

    private static final String MANIFEST  = "meridian-azimuth-v1@d709385d19c5";
    private static final String CAMPAIGN  = "cms-fleet-gps-10s";
    private static final String CURRENT   = CAMPAIGN + "@abc123def456";
    private static final long   T0        = 1_000_000L;
    private static final long   T1        = 2_000_000L;

    // ── helpers ───────────────────────────────────────────────────────────────

    private static Set<String> docs(String... ids) {
        return new HashSet<>(Arrays.asList(ids));
    }

    private static ReconcileResult reconcile(Set<String> docs,
                                              String current,
                                              String notSentReason,
                                              CarState prev,
                                              int checkIns) {
        return CheckinReconciler.reconcile(
                docs, MANIFEST, CAMPAIGN, current, notSentReason, prev, checkIns, T1);
    }

    // ── HEALTHY ───────────────────────────────────────────────────────────────

    @Test
    public void testHealthy_currentAndManifestPresent() {
        Set<String> docs = docs(CURRENT, MANIFEST);
        ReconcileResult r = reconcile(docs, CURRENT, null, null, 5);
        assertEquals(Status.HEALTHY, r.state.status);
        assertEquals(CURRENT, r.state.carSyncId);
        assertNull(r.state.syncReason);
        assertTrue(r.changed);
    }

    @Test
    public void testHealthy_requiresManifest() {
        // Scheme present but manifest absent → NOT HEALTHY
        Set<String> docs = docs(CURRENT);
        ReconcileResult r = reconcile(docs, CURRENT, null, null, 5);
        assertNotEquals(Status.HEALTHY, r.state.status);
    }

    @Test
    public void testHealthy_requiresCurrentScheme() {
        // Manifest present but scheme absent → NOT HEALTHY
        Set<String> docs = docs(MANIFEST);
        ReconcileResult r = reconcile(docs, CURRENT, null, null, 5);
        assertNotEquals(Status.HEALTHY, r.state.status);
    }

    // ── PENDING: manifest absent ──────────────────────────────────────────────

    @Test
    public void testPending_schemeHeldManifestAbsent() {
        // Car holds the current scheme but manifest is not in documents
        Set<String> docs = docs(CURRENT);
        ReconcileResult r = reconcile(docs, CURRENT, null, null, 5);
        assertEquals(Status.PENDING, r.state.status);
        assertEquals("decoder manifest not active on car", r.state.syncReason);
        assertEquals(CURRENT, r.state.carSyncId);
    }

    // ── OUTDATED ──────────────────────────────────────────────────────────────

    @Test
    public void testOutdated_differentVersion() {
        String oldId = CAMPAIGN + "@000000000000";
        Set<String> docs = docs(oldId, MANIFEST);
        ReconcileResult r = reconcile(docs, CURRENT, null, null, 5);
        assertEquals(Status.OUTDATED, r.state.status);
        assertEquals(oldId, r.state.carSyncId);
        assertNull(r.state.syncReason);
    }

    @Test
    public void testOutdated_legacyBareName() {
        // The bare campaign name (no @) is treated as an outdated version
        Set<String> docs = docs(CAMPAIGN, MANIFEST);
        ReconcileResult r = reconcile(docs, CURRENT, null, null, 5);
        assertEquals(Status.OUTDATED, r.state.status);
        assertEquals(CAMPAIGN, r.state.carSyncId);
    }

    @Test
    public void testOutdated_picksLexGreatestWhenMultiple() {
        // Multiple outdated versions → picks lexicographically greatest
        String low  = CAMPAIGN + "@111111aaaaaa";
        String high = CAMPAIGN + "@eeeeeeeeeeee";
        String mid  = CAMPAIGN + "@888888aaaaaa";
        Set<String> docs = docs(low, high, mid, MANIFEST);
        ReconcileResult r = reconcile(docs, CURRENT, null, null, 5);
        assertEquals(Status.OUTDATED, r.state.status);
        assertEquals(high, r.state.carSyncId);
    }

    @Test
    public void testOutdated_currentPresentTakesHigherPriority() {
        // If current ID is also present alongside outdated ones → HEALTHY (not OUTDATED)
        // (Both scheme and manifest must be present for HEALTHY)
        String oldId = CAMPAIGN + "@000000000000";
        Set<String> docs = docs(CURRENT, oldId, MANIFEST);
        ReconcileResult r = reconcile(docs, CURRENT, null, null, 5);
        assertEquals(Status.HEALTHY, r.state.status);
        assertEquals(CURRENT, r.state.carSyncId);
    }

    // ── PENDING: not enough check-ins ─────────────────────────────────────────

    @Test
    public void testPending_zeroCheckIns() {
        ReconcileResult r = reconcile(docs(MANIFEST), CURRENT, null, null, 0);
        assertEquals(Status.PENDING, r.state.status);
        assertNull(r.state.carSyncId);
    }

    @Test
    public void testPending_twoCheckIns() {
        // 2 < 3 → PENDING
        ReconcileResult r = reconcile(docs(MANIFEST), CURRENT, null, null, 2);
        assertEquals(Status.PENDING, r.state.status);
    }

    @Test
    public void testPending_exactlyTwoCheckIns_notMissing() {
        // Threshold is strictly < 3; 2 → PENDING
        ReconcileResult r = reconcile(Collections.emptySet(), CURRENT, null, null, 2);
        assertEquals(Status.PENDING, r.state.status);
    }

    // ── MISSING ───────────────────────────────────────────────────────────────

    @Test
    public void testMissing_threeCheckIns() {
        // 3 >= 3 → MISSING (no version held)
        ReconcileResult r = reconcile(Collections.emptySet(), CURRENT, null, null, 3);
        assertEquals(Status.MISSING, r.state.status);
        assertNull(r.state.carSyncId);
        assertEquals("car checked in 3 or more times without it", r.state.syncReason);
    }

    @Test
    public void testMissing_manyCheckIns() {
        ReconcileResult r = reconcile(Collections.emptySet(), CURRENT, null, null, 100);
        assertEquals(Status.MISSING, r.state.status);
    }

    @Test
    public void testMissing_threshold_twoNotMissing() {
        // 2 < 3 → PENDING, not MISSING (threshold boundary: off-by-one mutant catcher)
        ReconcileResult r = reconcile(Collections.emptySet(), CURRENT, null, null, 2);
        assertNotEquals(Status.MISSING, r.state.status);
        assertEquals(Status.PENDING, r.state.status);
    }

    // ── NOT_SENT ──────────────────────────────────────────────────────────────

    @Test
    public void testNotSent_reasonRecorded() {
        ReconcileResult r = reconcile(docs(CURRENT, MANIFEST), CURRENT,
                                      "INVALID: bad condition", null, 5);
        assertEquals(Status.NOT_SENT, r.state.status);
        assertEquals("INVALID: bad condition", r.state.syncReason);
    }

    @Test
    public void testNotSent_heldVersionStillRecorded() {
        // Car holds an old version; row is NOT_SENT; carSyncId should still record the held version
        String oldId = CAMPAIGN + "@000000000000";
        ReconcileResult r = reconcile(docs(oldId, MANIFEST), CURRENT,
                                      "MANIFEST_MISMATCH: bad manifest", null, 5);
        assertEquals(Status.NOT_SENT, r.state.status);
        assertEquals(oldId, r.state.carSyncId);
    }

    @Test
    public void testNotSent_noHeldVersion() {
        ReconcileResult r = reconcile(docs(MANIFEST), CURRENT,
                                      "DUPLICATE: lower campaignId", null, 5);
        assertEquals(Status.NOT_SENT, r.state.status);
        assertNull(r.state.carSyncId);
    }

    // ── carSyncSince stability ────────────────────────────────────────────────

    @Test
    public void testCarSyncSince_stableWhileIdUnchanged() {
        // First call: establish HEALTHY at T0
        CarState prev = new CarState(Status.HEALTHY, CURRENT, T0, null);
        ReconcileResult r = CheckinReconciler.reconcile(
                docs(CURRENT, MANIFEST), MANIFEST, CAMPAIGN, CURRENT, null, prev, 5, T1);
        // carSyncSince must stay T0 because carSyncId did not change
        assertEquals(T0, r.state.carSyncSince);
        assertFalse(r.changed); // status, carSyncId, reason all same → not changed
    }

    @Test
    public void testCarSyncSince_resetsWhenIdChanges() {
        String newId = CAMPAIGN + "@newnewnewnew";
        CarState prev = new CarState(Status.HEALTHY, CURRENT, T0, null);
        ReconcileResult r = CheckinReconciler.reconcile(
                docs(newId, MANIFEST), MANIFEST, CAMPAIGN, newId, null, prev, 5, T1);
        assertEquals(T1, r.state.carSyncSince);
        assertTrue(r.changed);
    }

    @Test
    public void testCarSyncSince_resetsWhenIdChangesFromNull() {
        // Previous had null carSyncId; now we get a held version
        String oldId = CAMPAIGN + "@000000000000";
        CarState prev = new CarState(Status.PENDING, null, T0, null);
        ReconcileResult r = CheckinReconciler.reconcile(
                docs(oldId, MANIFEST), MANIFEST, CAMPAIGN, CURRENT, null, prev, 5, T1);
        // oldId != null → since resets
        assertEquals(T1, r.state.carSyncSince);
    }

    @Test
    public void testCarSyncSince_stableNullToNull() {
        // Previous had null carSyncId and new state also has null → since stays
        CarState prev = new CarState(Status.PENDING, null, T0, null);
        ReconcileResult r = CheckinReconciler.reconcile(
                Collections.emptySet(), MANIFEST, CAMPAIGN, CURRENT, null, prev, 2, T1);
        // null → null: since is kept
        assertEquals(T0, r.state.carSyncSince);
    }

    // ── changed flag ─────────────────────────────────────────────────────────

    @Test
    public void testChanged_noPrevious() {
        ReconcileResult r = reconcile(docs(CURRENT, MANIFEST), CURRENT, null, null, 5);
        assertTrue(r.changed);
    }

    @Test
    public void testChanged_sameStatusSameId() {
        CarState prev = new CarState(Status.HEALTHY, CURRENT, T0, null);
        ReconcileResult r = CheckinReconciler.reconcile(
                docs(CURRENT, MANIFEST), MANIFEST, CAMPAIGN, CURRENT, null, prev, 5, T1);
        assertFalse(r.changed);
    }

    @Test
    public void testChanged_statusDiffers() {
        CarState prev = new CarState(Status.PENDING, null, T0, null);
        ReconcileResult r = CheckinReconciler.reconcile(
                docs(CURRENT, MANIFEST), MANIFEST, CAMPAIGN, CURRENT, null, prev, 5, T1);
        assertTrue(r.changed);
    }

    @Test
    public void testChanged_syncReasonDiffers() {
        CarState prev = new CarState(Status.NOT_SENT, null, T0, "old reason");
        ReconcileResult r = CheckinReconciler.reconcile(
                Collections.emptySet(), MANIFEST, CAMPAIGN, null, "new reason", prev, 5, T1);
        assertTrue(r.changed);
    }

    // ── Edge: documents from other campaigns are ignored ──────────────────────

    @Test
    public void testOtherCampaignDocumentsIgnored() {
        // Documents contain a different campaign and the manifest, but not ours
        Set<String> docs = docs("other-campaign@abc123def456", MANIFEST);
        ReconcileResult r = reconcile(docs, CURRENT, null, null, 5);
        // No HEALTHY, no OUTDATED for our campaign
        assertNotEquals(Status.HEALTHY,  r.state.status);
        assertNotEquals(Status.OUTDATED, r.state.status);
    }

    // ── Edge: null currentSchemeSyncId ────────────────────────────────────────

    @Test
    public void testNullCurrentScheme_pending() {
        // No current ID assigned yet → can't be HEALTHY or OUTDATED; check-ins < 3
        ReconcileResult r = reconcile(docs(MANIFEST), null, null, null, 1);
        assertEquals(Status.PENDING, r.state.status);
    }

    @Test
    public void testNullCurrentScheme_missing() {
        // No current ID and enough check-ins → MISSING
        ReconcileResult r = reconcile(Collections.emptySet(), null, null, null, 3);
        assertEquals(Status.MISSING, r.state.status);
    }

    // ── Mutant catcher: name-only match is not HEALTHY ────────────────────────

    @Test
    public void testNameOnlyMatchNotHealthy() {
        // A doc that matches CAMPAIGN (bare name, no @) is OUTDATED, never HEALTHY
        Set<String> docs = docs(CAMPAIGN, MANIFEST);
        ReconcileResult r = reconcile(docs, CURRENT, null, null, 5);
        assertNotEquals("Bare name should not be HEALTHY — name-only match mutant",
                Status.HEALTHY, r.state.status);
        assertEquals(Status.OUTDATED, r.state.status);
    }

    // ── Mutant catcher: HEALTHY requires manifest (not just scheme) ───────────

    @Test
    public void testHealthyRequiresManifestExplicitly() {
        // Current scheme in documents but manifest is NOT — must not be HEALTHY
        ReconcileResult r = reconcile(docs(CURRENT), CURRENT, null, null, 5);
        assertNotEquals("HEALTHY without manifest check is a mutant",
                Status.HEALTHY, r.state.status);
        // Should be PENDING (scheme held, manifest absent)
        assertEquals(Status.PENDING, r.state.status);
        assertEquals("decoder manifest not active on car", r.state.syncReason);
    }

    // ── Mutant catcher: carSyncSince must not reset on every call ─────────────

    @Test
    public void testCarSyncSinceNotResetOnEveryCall() {
        // Three consecutive HEALTHY calls with same ID; since must remain T0 throughout
        CarState prev = new CarState(Status.HEALTHY, CURRENT, T0, null);
        for (long t = T1; t < T1 + 5; t++) {
            ReconcileResult r = CheckinReconciler.reconcile(
                    docs(CURRENT, MANIFEST), MANIFEST, CAMPAIGN, CURRENT, null, prev, 5, t);
            assertEquals("carSyncSince must not reset on every call",
                    T0, r.state.carSyncSince);
            prev = r.state;
        }
    }

    // ── Mutant catcher: MISSING threshold (< 3 vs <= 2 or < 2) ──────────────

    @Test
    public void testMissingThreshold_exactlyThree() {
        // checkInsSinceLastPublish == 3 → MISSING (not PENDING)
        ReconcileResult r = reconcile(Collections.emptySet(), CURRENT, null, null, 3);
        assertEquals("checkIns=3 must be MISSING, not PENDING — threshold mutant",
                Status.MISSING, r.state.status);
    }

    @Test
    public void testMissingThreshold_twoIsPending() {
        // checkInsSinceLastPublish == 2 → PENDING (not MISSING)
        ReconcileResult r = reconcile(Collections.emptySet(), CURRENT, null, null, 2);
        assertEquals("checkIns=2 must be PENDING, not MISSING — threshold mutant",
                Status.PENDING, r.state.status);
    }

    /** Every PENDING and MISSING state names why (review Group 2 c1). */
    @Test
    public void pendingAndMissingCarryAReason() {
        CheckinReconciler.ReconcileResult p = CheckinReconciler.reconcile(
                new HashSet<>(Arrays.asList("meridian-azimuth-v1@m")), "meridian-azimuth-v1@m", "c", "c@1", null, null, 0, 1000L);
        assertEquals(Status.PENDING, p.state.status);
        assertNotNull(p.state.syncReason);
        CheckinReconciler.ReconcileResult m = CheckinReconciler.reconcile(
                new HashSet<>(Arrays.asList("meridian-azimuth-v1@m")), "meridian-azimuth-v1@m", "c", "c@1", null, null, 3, 1000L);
        assertEquals(Status.MISSING, m.state.status);
        assertNotNull(m.state.syncReason);
    }

    /** A steady MISSING state is not a change on later check-ins (no DDB write per check-in). */
    @Test
    public void steadyMissingIsNotAChange() {
        CheckinReconciler.ReconcileResult first = CheckinReconciler.reconcile(
                Collections.emptySet(), "m", "c", "c@1", null, null, 3, 1000L);
        CheckinReconciler.ReconcileResult later = CheckinReconciler.reconcile(
                Collections.emptySet(), "m", "c", "c@1", null, first.state, 6, 2000L);
        assertEquals(Status.MISSING, later.state.status);
        assertFalse(later.changed);
    }

    // ── EXPIRED (spec 2026-12-23-campaign-schedule, Fix Group 4) ─────────────

    private static ReconcileResult reconcileAt(Set<String> docs, String current, String notSent, CarState prev,
                                                int checkIns, long expiryMs) {
        return CheckinReconciler.reconcile(docs, MANIFEST, CAMPAIGN, current, notSent, prev, checkIns, T1, expiryMs);
    }

    @Test
    public void testExpired_absentAfterExpiry_evenBeforeThreeCheckins() {
        for (int n : new int[] {0, 1, 3, 9}) {
            ReconcileResult r = reconcileAt(docs(MANIFEST), CURRENT, null, null, n, T1);
            assertEquals("check-ins " + n, Status.EXPIRED, r.state.status);
            assertNull(r.state.carSyncId);
            assertEquals(CheckinReconciler.EXPIRED_REASON, r.state.syncReason);
        }
    }

    @Test
    public void testExpired_notBeforeExpiry() {
        assertEquals(Status.MISSING, reconcileAt(docs(MANIFEST), CURRENT, null, null, 5, T1 + 1).state.status);
        assertEquals(Status.PENDING, reconcileAt(docs(MANIFEST), CURRENT, null, null, 1, T1 + 1).state.status);
    }

    @Test
    public void testExpired_heldSchemeStaysHealthy() {
        // Clock skew: the car still holds it, so it is collecting.
        assertEquals(Status.HEALTHY, reconcileAt(docs(CURRENT, MANIFEST), CURRENT, null, null, 5, T0).state.status);
    }

    @Test
    public void testExpired_olderVersionHeldStaysOutdated() {
        String older = CAMPAIGN + "@000000000000";
        ReconcileResult r = reconcileAt(docs(older, MANIFEST), CURRENT, null, null, 5, T0);
        assertEquals(Status.OUTDATED, r.state.status);
        assertEquals(older, r.state.carSyncId);
    }

    @Test
    public void testExpired_notSentWins() {
        assertEquals(Status.NOT_SENT, reconcileAt(docs(MANIFEST), null, "INVALID: x", null, 5, T0).state.status);
    }

    @Test
    public void testExpired_heldWithoutManifestStaysPending() {
        assertEquals(Status.PENDING, reconcileAt(docs(CURRENT), CURRENT, null, null, 5, T0).state.status);
    }

    @Test
    public void testExpired_stableAcrossCheckins() {
        // A later check-in (now moves on) keeps the first carSyncSince and reports no change (review FG4-1 W1).
        CarState first = reconcileAt(docs(MANIFEST), CURRENT, null, null, 3, T0).state;
        assertEquals(T1, first.carSyncSince);
        ReconcileResult again = CheckinReconciler.reconcile(
                docs(MANIFEST), MANIFEST, CAMPAIGN, CURRENT, null, first, 4, T1 + 60_000L, T0);
        assertEquals(Status.EXPIRED, again.state.status);
        assertFalse(again.changed);
        assertEquals(T1, again.state.carSyncSince);
    }

    @Test
    public void testUnscheduledOverload_neverExpired() {
        // The 8-argument form (state templates, unscheduled rows) has no expiry.
        assertEquals(Status.MISSING, reconcile(docs(MANIFEST), CURRENT, null, null, 5).state.status);
    }
}
