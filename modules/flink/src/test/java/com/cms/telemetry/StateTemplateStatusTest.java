// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
/*
 * Tests for StateTemplateStatus.derive.
 *
 * Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D6 step 4.
 *
 * Covers every rule in derive() and catches each listed mutant:
 *   M1 — current manifest used instead of the sent one
 *   M2 — HEALTHY on ID only (pass a manifest that is always in docs)
 *   M3 — NOT_SENT dropped for capped templates
 *   M4a — undecodable list unsorted
 *   M4b — undecodable list unfiltered (decodable signals included)
 */
package com.cms.telemetry;

import com.cms.telemetry.CheckinReconciler.CarState;
import com.cms.telemetry.CheckinReconciler.Status;
import org.junit.Test;

import java.util.*;

import static org.junit.Assert.*;

public class StateTemplateStatusTest {

    // ── Constants ─────────────────────────────────────────────────────────────

    private static final long   NOW              = 1_000_000_000L;
    private static final String MANIFEST         = "cms-manifest@abc123def456";
    private static final String OLD_MANIFEST     = "cms-manifest@000000000000";
    private static final List<Integer> SIGS_12   = Arrays.asList(1, 2);
    private static final List<Integer> SIGS_123  = Arrays.asList(1, 2, 3);

    // ── Helper: compute sync ID ───────────────────────────────────────────────

    private static String sid(String name, List<Integer> sigs, Long periodMs) {
        return StateTemplateSyncIds.syncId(name, sigs, periodMs);
    }

    // ── Helper: build a Plan directly ────────────────────────────────────────
    //
    // We build Plan objects manually so we can control plan.next.sent precisely
    // without depending on StateTemplateSync's send-decision logic.

    /**
     * Build a minimal Plan for one kept template with a specific sent-map entry.
     *
     * @param name         template name
     * @param sigs         signal IDs
     * @param periodMs     null = on-change
     * @param sentManifest manifest to record in the sent-map entry (null = no entry)
     */
    private static StateTemplateSync.Plan planFor(String name, List<Integer> sigs,
                                                   Long periodMs, String sentManifest) {
        StateTemplateSync.Desired d = new StateTemplateSync.Desired(
                name, sigs, periodMs, false, 0L);

        String syncId = sid(name, sigs, periodMs);

        // Build the sent map
        Map<String, StateTemplateSync.SentEntry> sentMap = new LinkedHashMap<>();
        if (sentManifest != null) {
            sentMap.put(syncId, new StateTemplateSync.SentEntry(name, sigs, sentManifest, NOW - 1000));
        }

        StateTemplateSync.SyncRecord next = new StateTemplateSync.SyncRecord(
                1L, NOW - 1000, sentManifest,
                Collections.emptySet(), 0L, 0, sentMap);

        Map<String, String>  syncIdByName = Collections.singletonMap(name, syncId);
        Map<String, String>  notSent      = Collections.emptyMap();

        return new StateTemplateSync.Plan(null, next, Collections.singletonList(d),
                notSent, syncIdByName);
    }

    /**
     * Build a Plan where {@code cappedName} is in {@code notSent} with {@code reason},
     * and {@code keptName} is in {@code kept}.
     */
    private static StateTemplateSync.Plan planWithNotSent(String keptName, List<Integer> keptSigs,
                                                           String cappedName, String reason) {
        StateTemplateSync.Desired dk = new StateTemplateSync.Desired(
                keptName, keptSigs, null, false, 0L);
        String keptSid = sid(keptName, keptSigs, null);

        Map<String, StateTemplateSync.SentEntry> sentMap = new LinkedHashMap<>();
        sentMap.put(keptSid, new StateTemplateSync.SentEntry(keptName, keptSigs, MANIFEST, NOW - 1000));

        StateTemplateSync.SyncRecord next = new StateTemplateSync.SyncRecord(
                1L, NOW - 1000, MANIFEST, Collections.emptySet(), 0L, 0, sentMap);

        Map<String, String> syncIdByName = Collections.singletonMap(keptName, keptSid);
        Map<String, String> notSent      = Collections.singletonMap(cappedName, reason);

        return new StateTemplateSync.Plan(null, next, Collections.singletonList(dk),
                notSent, syncIdByName);
    }

    // ── Helper: call derive with minimal maps ─────────────────────────────────

    private static Map<String, StateTemplateStatus.Result> derive(
            StateTemplateSync.Plan plan,
            Set<String> checkinDocs,
            String manifestSyncId,
            Set<Integer> decodable) {
        return StateTemplateStatus.derive(plan, checkinDocs, manifestSyncId, decodable,
                Collections.emptyMap(), Collections.emptyMap(), NOW);
    }

    private static Map<String, StateTemplateStatus.Result> derive(
            StateTemplateSync.Plan plan,
            Set<String> checkinDocs,
            String manifestSyncId,
            Set<Integer> decodable,
            Map<String, CarState> previous,
            Map<String, Integer> checkinsSince) {
        return StateTemplateStatus.derive(plan, checkinDocs, manifestSyncId, decodable,
                previous, checkinsSince, NOW);
    }

    // ── 1. HEALTHY: ID and sent manifest both present ─────────────────────────

    @Test
    public void healthy_whenIdAndSentManifestInCheckin() {
        String syncId = sid("t1", SIGS_12, null);
        StateTemplateSync.Plan plan = planFor("t1", SIGS_12, null, MANIFEST);

        Set<String> docs = new HashSet<>(Arrays.asList(syncId, MANIFEST));
        Map<String, StateTemplateStatus.Result> res = derive(plan, docs, MANIFEST,
                new HashSet<>(SIGS_12));

        assertEquals(Status.HEALTHY, res.get("t1").state.status);
        assertEquals(syncId, res.get("t1").state.carSyncId);
        assertTrue("first observation must be changed", res.get("t1").changed);
    }

    // ── 2. M1: derive uses the SENT manifest, not the current manifest ────────
    //   Set-up: sent manifest = OLD_MANIFEST, current manifestSyncId = MANIFEST.
    //   Docs has the template's syncId AND OLD_MANIFEST but NOT MANIFEST.
    //   Expected: HEALTHY (old manifest found in docs).
    //   M1 mutant (use MANIFEST instead): reconcile passes MANIFEST, not in docs → PENDING.

    @Test
    public void healthy_usesSentManifestNotCurrentManifest() {
        String syncId = sid("t1", SIGS_12, null);
        // Sent entry records OLD_MANIFEST; current manifest is MANIFEST.
        StateTemplateSync.Plan plan = planFor("t1", SIGS_12, null, OLD_MANIFEST);

        // Docs has syncId + OLD_MANIFEST, but NOT current MANIFEST.
        Set<String> docs = new HashSet<>(Arrays.asList(syncId, OLD_MANIFEST));

        Map<String, StateTemplateStatus.Result> res = derive(plan, docs, MANIFEST,
                Collections.emptySet());

        assertEquals("HEALTHY requires the sent manifest (OLD_MANIFEST), not the current one",
                Status.HEALTHY, res.get("t1").state.status);
    }

    // ── 3. M2: HEALTHY on ID only is refused ─────────────────────────────────
    //   Sent manifest = OLD_MANIFEST; current manifest = MANIFEST (in docs).
    //   Docs has syncId + MANIFEST but NOT OLD_MANIFEST.
    //   Expected: PENDING (sent manifest OLD_MANIFEST not in docs).
    //   M2 mutant (always pass current MANIFEST to reconcile): HEALTHY because MANIFEST is in docs.

    @Test
    public void pending_whenCurrentManifestInDocsButNotSentManifest() {
        String syncId = sid("t1", SIGS_12, null);
        // Sent entry records OLD_MANIFEST; current is MANIFEST.
        StateTemplateSync.Plan plan = planFor("t1", SIGS_12, null, OLD_MANIFEST);

        // Docs has syncId + MANIFEST (current), but NOT OLD_MANIFEST (sent).
        Set<String> docs = new HashSet<>(Arrays.asList(syncId, MANIFEST));

        Map<String, StateTemplateStatus.Result> res = derive(plan, docs, MANIFEST,
                Collections.emptySet());

        assertEquals("ID held + current manifest in docs but sent manifest absent → PENDING",
                Status.PENDING, res.get("t1").state.status);
    }

    // ── 4. PENDING: ID held but neither manifest in docs ─────────────────────

    @Test
    public void pending_whenIdHeldButManifestAbsent() {
        String syncId = sid("t1", SIGS_12, null);
        StateTemplateSync.Plan plan = planFor("t1", SIGS_12, null, MANIFEST);

        // Only the syncId is in docs, no manifest.
        Set<String> docs = Collections.singleton(syncId);

        Map<String, StateTemplateStatus.Result> res = derive(plan, docs, MANIFEST,
                Collections.emptySet());

        assertEquals(Status.PENDING, res.get("t1").state.status);
        assertEquals(syncId, res.get("t1").state.carSyncId);
    }

    // ── 5. PENDING: not in check-in and few check-ins elapsed ────────────────

    @Test
    public void pending_whenNotInCheckinAndFewCheckins() {
        StateTemplateSync.Plan plan = planFor("t1", SIGS_12, null, MANIFEST);

        Map<String, StateTemplateStatus.Result> res = derive(plan,
                Collections.emptySet(), MANIFEST, Collections.emptySet(),
                Collections.emptyMap(),
                Collections.singletonMap("t1", 2));  // < 3

        assertEquals(Status.PENDING, res.get("t1").state.status);
    }

    // ── 6. MISSING: not in check-in and enough check-ins elapsed ─────────────

    @Test
    public void missing_whenNotInCheckinAndEnoughCheckins() {
        StateTemplateSync.Plan plan = planFor("t1", SIGS_12, null, MANIFEST);

        Map<String, StateTemplateStatus.Result> res = derive(plan,
                Collections.emptySet(), MANIFEST, Collections.emptySet(),
                Collections.emptyMap(),
                Collections.singletonMap("t1", 3));

        assertEquals(Status.MISSING, res.get("t1").state.status);
    }

    // ── 7. OUTDATED: an older version is held ────────────────────────────────

    @Test
    public void outdated_whenOlderVersionHeld() {
        String syncId = sid("t1", SIGS_12, null);
        StateTemplateSync.Plan plan = planFor("t1", SIGS_12, null, MANIFEST);

        // Car holds a stale ID with the same base name "lks:t1".
        String oldId = "lks:t1@000000000000";
        Set<String> docs = new HashSet<>(Arrays.asList(oldId, MANIFEST));

        Map<String, StateTemplateStatus.Result> res = derive(plan, docs, MANIFEST,
                Collections.emptySet());

        assertEquals(Status.OUTDATED, res.get("t1").state.status);
        assertEquals(oldId, res.get("t1").state.carSyncId);
    }

    // ── 8. M3: NOT_SENT for capped templates appears in result ───────────────
    //   plan.notSent has an entry; derive must include it in the returned map.
    //   M3 mutant (drop notSent): result won't have the entry → assertion fails.

    @Test
    public void notSent_forCappedTemplateAppearsInResult() {
        // "t-kept" is kept; "t-capped" is NOT_SENT (over the per-car limit).
        StateTemplateSync.Plan plan = planWithNotSent(
                "t-kept", SIGS_12, "t-capped", "per-car limit of 20 exceeded");

        String keptSid = sid("t-kept", SIGS_12, null);
        Set<String> docs = new HashSet<>(Arrays.asList(keptSid, MANIFEST));

        Map<String, StateTemplateStatus.Result> res = derive(plan, docs, MANIFEST,
                new HashSet<>(SIGS_12));

        assertTrue("capped template must be in the result", res.containsKey("t-capped"));
        assertEquals(Status.NOT_SENT, res.get("t-capped").state.status);
        assertEquals("per-car limit of 20 exceeded", res.get("t-capped").state.syncReason);

        // Kept template still present and healthy.
        assertTrue(res.containsKey("t-kept"));
        assertEquals(Status.HEALTHY, res.get("t-kept").state.status);
    }

    @Test
    public void notSent_undecodableListIsEmpty() {
        StateTemplateSync.Plan plan = planWithNotSent(
                "t-kept", SIGS_12, "t-capped", "per-car limit of 20 exceeded");

        Map<String, StateTemplateStatus.Result> res = derive(plan,
                Collections.emptySet(), MANIFEST, Collections.emptySet());

        assertTrue("undecodable list must be empty for NOT_SENT templates",
                res.get("t-capped").undecodableSignals.isEmpty());
    }

    // ── 9. M4a: undecodable list is sorted ───────────────────────────────────
    //   Template has signals in unsorted order [5, 1, 3, 2]; decodable = {2, 3}.
    //   Expected undecodable: [1, 5]  (sorted, filtered).
    //   M4a mutant (no sort): insertion order gives [5, 1], which != [1, 5].

    @Test
    public void undecodable_isSorted() {
        List<Integer> sigs = Arrays.asList(5, 1, 3, 2);  // 5 and 1 are undecodable, in that order
        StateTemplateSync.Plan plan = planFor("t1", sigs, null, MANIFEST);

        Set<Integer> decodable = new HashSet<>(Arrays.asList(2, 3));
        Map<String, StateTemplateStatus.Result> res = derive(plan,
                Collections.emptySet(), MANIFEST, decodable);

        assertEquals("undecodable signals must be sorted",
                Arrays.asList(1, 5), res.get("t1").undecodableSignals);
    }

    // ── 10. M4b: undecodable list is filtered ────────────────────────────────
    //   Template has signals [1, 2, 3]; decodable = {2}.
    //   Expected undecodable: [1, 3] (not [1, 2, 3]).
    //   M4b mutant (no filter): returns [1, 2, 3], which != [1, 3].

    @Test
    public void undecodable_isFiltered() {
        List<Integer> sigs = Arrays.asList(1, 2, 3);
        StateTemplateSync.Plan plan = planFor("t1", sigs, null, MANIFEST);

        Set<Integer> decodable = Collections.singleton(2);
        Map<String, StateTemplateStatus.Result> res = derive(plan,
                Collections.emptySet(), MANIFEST, decodable);

        assertEquals("decodable signals must not appear in undecodable list",
                Arrays.asList(1, 3), res.get("t1").undecodableSignals);
    }

    @Test
    public void undecodable_emptyWhenAllDecodable() {
        StateTemplateSync.Plan plan = planFor("t1", SIGS_12, null, MANIFEST);

        Set<Integer> decodable = new HashSet<>(SIGS_12);
        Map<String, StateTemplateStatus.Result> res = derive(plan,
                Collections.emptySet(), MANIFEST, decodable);

        assertTrue(res.get("t1").undecodableSignals.isEmpty());
    }

    @Test
    public void undecodable_isDeduplicated() {
        // Duplicate signal 1 in the template; both are undecodable.
        List<Integer> sigs = Arrays.asList(1, 1, 2);
        StateTemplateSync.Plan plan = planFor("t1", sigs, null, MANIFEST);

        Map<String, StateTemplateStatus.Result> res = derive(plan,
                Collections.emptySet(), MANIFEST, Collections.emptySet());

        // De-duped: [1, 2] not [1, 1, 2].
        assertEquals(Arrays.asList(1, 2), res.get("t1").undecodableSignals);
    }

    // ── 11. changed flag ──────────────────────────────────────────────────────

    @Test
    public void changed_trueOnFirstObservation() {
        StateTemplateSync.Plan plan = planFor("t1", SIGS_12, null, MANIFEST);

        Map<String, StateTemplateStatus.Result> res = derive(plan,
                Collections.emptySet(), MANIFEST, Collections.emptySet());

        assertTrue("no previous state → changed must be true", res.get("t1").changed);
    }

    @Test
    public void changed_falseWhenStateUnchanged() {
        StateTemplateSync.Plan plan = planFor("t1", SIGS_12, null, MANIFEST);

        // Derive once to get the initial state.
        Map<String, StateTemplateStatus.Result> first = derive(plan,
                Collections.emptySet(), MANIFEST, Collections.emptySet(),
                Collections.emptyMap(),
                Collections.singletonMap("t1", 2));  // PENDING

        // Derive again with the same previous state.
        Map<String, CarState> previousMap = Collections.singletonMap("t1", first.get("t1").state);
        Map<String, StateTemplateStatus.Result> second = derive(plan,
                Collections.emptySet(), MANIFEST, Collections.emptySet(),
                previousMap,
                Collections.singletonMap("t1", 2));  // still PENDING

        assertFalse("same state → changed must be false", second.get("t1").changed);
    }

    @Test
    public void changed_trueWhenStatusChanges() {
        String syncId = sid("t1", SIGS_12, null);
        StateTemplateSync.Plan plan = planFor("t1", SIGS_12, null, MANIFEST);

        // Previous: PENDING (syncId not in docs).
        CarState prev = new CarState(Status.PENDING, null, NOW - 5000, "sent, not yet in a check-in");
        Map<String, CarState> previousMap = Collections.singletonMap("t1", prev);

        // Now: HEALTHY (both syncId and manifest in docs).
        Set<String> docs = new HashSet<>(Arrays.asList(syncId, MANIFEST));
        Map<String, StateTemplateStatus.Result> res = derive(plan, docs, MANIFEST,
                Collections.emptySet(), previousMap, Collections.emptyMap());

        assertTrue("status changed PENDING → HEALTHY, changed must be true", res.get("t1").changed);
        assertEquals(Status.HEALTHY, res.get("t1").state.status);
    }

    // ── 12. Fallback to current manifest when sent-map entry is absent ────────

    @Test
    public void fallback_toCurrentManifestWhenNoSentEntry() {
        // Plan has no sent-map entry for t1 (sentManifest = null in planFor).
        String syncId = sid("t1", SIGS_12, null);
        StateTemplateSync.Plan plan = planFor("t1", SIGS_12, null, null /* no sent entry */);

        // Docs has syncId + current MANIFEST.
        Set<String> docs = new HashSet<>(Arrays.asList(syncId, MANIFEST));

        Map<String, StateTemplateStatus.Result> res = derive(plan, docs, MANIFEST,
                Collections.emptySet());

        // Fallback uses MANIFEST; it is in docs → HEALTHY.
        assertEquals("fallback to manifestSyncId when no sent entry → HEALTHY",
                Status.HEALTHY, res.get("t1").state.status);
    }

    // ── 13. Result map covers all templates ───────────────────────────────────

    @Test
    public void resultMap_coversAllTemplates() {
        StateTemplateSync.Plan plan = planWithNotSent(
                "t-kept", SIGS_12, "t-capped", "per-car limit of 20 exceeded");

        Map<String, StateTemplateStatus.Result> res = derive(plan,
                Collections.emptySet(), MANIFEST, Collections.emptySet());

        assertEquals("result must have one entry per kept + notSent template", 2, res.size());
        assertTrue(res.containsKey("t-kept"));
        assertTrue(res.containsKey("t-capped"));
    }

    // ── 14. Base-name matching: "lks:" prefix passed to reconciler ────────────
    //   The reconciler filters docs by base name "lks:{name}".  A doc with a
    //   different prefix (e.g. a campaign ID) must not affect the LKS status.

    @Test
    public void baseName_lksPrefix_isolatesFromCampaignDocs() {
        String syncId = sid("vehicle-status", SIGS_12, null);
        StateTemplateSync.Plan plan = planFor("vehicle-status", SIGS_12, null, MANIFEST);

        // Docs has the LKS syncId, the manifest, AND a campaign doc with a similar name.
        Set<String> docs = new HashSet<>(Arrays.asList(
                syncId, MANIFEST,
                "vehicle-status@abc123"));  // campaign ID without "lks:" prefix → ignored

        Map<String, StateTemplateStatus.Result> res = derive(plan, docs, MANIFEST,
                Collections.emptySet());

        // The campaign doc must not appear as OUTDATED; status is HEALTHY.
        assertEquals(Status.HEALTHY, res.get("vehicle-status").state.status);
    }

    // ── 15. plan → manifest swap → derive: HEALTHY only with new manifest ─────
    //   This test drives StateTemplateSync.plan through a real manifest swap and
    //   then calls derive, verifying that HEALTHY requires the manifest the ID was
    //   SENT with (after the swap), not the previous manifest.
    //   Catches mutant R5: "on a manifest re-add the sent entry keeps the old manifest".
    //   With R5 mutant applied:
    //     - derive({syncId, manifest-v1}) → HEALTHY (old manifest found) → assertNotEquals fails.
    //     - derive({syncId, manifest-v2}) → not HEALTHY (sent entry still names v1) → assertEquals fails.

    @Test
    public void manifestSwap_healthyOnlyAfterNewManifestInCheckin() throws Exception {
        List<Integer> sigs = Arrays.asList(1, 2);
        StateTemplateSync.Desired d =
                new StateTemplateSync.Desired("t1", sigs, null, false, 0L);

        // ── First plan: send to car with manifest-v1 ──────────────────────────
        StateTemplateSync.Plan plan1 = StateTemplateSync.plan(
                Collections.singletonList(d),
                Collections.emptySet(),
                "manifest-v1",
                null,
                NOW);

        assertNotNull("first plan must send", plan1.message);
        String syncId = plan1.syncIdByName.get("t1");

        // ── Second plan: manifest changes to manifest-v2 ──────────────────────
        // Car now holds syncId from the first send; 60 s have elapsed (past cooldown).
        StateTemplateSync.Plan plan2 = StateTemplateSync.plan(
                Collections.singletonList(d),
                Collections.singleton(syncId),   // car holds the ID
                "manifest-v2",                   // manifest changed
                plan1.next,
                NOW + 60_000L);

        assertNotNull("manifest change must trigger a re-send", plan2.message);
        assertEquals("after swap, sent entry must name the new manifest",
                "manifest-v2", plan2.next.sent.get(syncId).manifest);

        // ── Derive with OLD manifest in check-in → NOT HEALTHY ────────────────
        Set<String> docsOld = new HashSet<>(Arrays.asList(syncId, "manifest-v1"));
        Map<String, StateTemplateStatus.Result> resOld = StateTemplateStatus.derive(
                plan2, docsOld, "manifest-v2",
                Collections.emptySet(),
                Collections.emptyMap(), Collections.emptyMap(),
                NOW + 60_000L);

        assertNotEquals(
                "old manifest in check-in must not produce HEALTHY (car bound to new manifest)",
                Status.HEALTHY, resOld.get("t1").state.status);

        // ── Derive with NEW manifest in check-in → HEALTHY ────────────────────
        Set<String> docsNew = new HashSet<>(Arrays.asList(syncId, "manifest-v2"));
        Map<String, StateTemplateStatus.Result> resNew = StateTemplateStatus.derive(
                plan2, docsNew, "manifest-v2",
                Collections.emptySet(),
                Collections.emptyMap(), Collections.emptyMap(),
                NOW + 60_000L);

        assertEquals("new manifest in check-in → HEALTHY",
                Status.HEALTHY, resNew.get("t1").state.status);
    }
}
