// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
/*
 * Tests for StateTemplateSync.plan.
 *
 * Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D6 steps 1-3 and 5.
 *
 * Covers every rule in plan() and catches each listed mutant:
 *   M1 — only-missing re-added after a manifest change
 *   M2 — version = now (instead of max(now, lastVersion+1))
 *   M3 — empty diff sent
 *   M4 — no back-off
 *   M5 — cap order reversed (builtIns last)
 *   M6 — held set not filtered to lks:
 */
package com.cms.telemetry;

import com.cms.telemetry.proto.StateTemplatesProto;
import org.junit.Test;

import java.util.*;

import static org.junit.Assert.*;

public class StateTemplateSyncTest {

    // ── Helper builders ──────────────────────────────────────────────────────

    private static StateTemplateSync.Desired desire(String name, List<Integer> signals,
                                                     Long periodMs, boolean builtIn,
                                                     long assignedAt) {
        return new StateTemplateSync.Desired(name, signals, periodMs, builtIn, assignedAt);
    }

    private static StateTemplateSync.SyncRecord emptyPrevious(String manifest) {
        return new StateTemplateSync.SyncRecord(0L, 0L, manifest, Collections.emptySet(),
                0L, 0, Collections.emptyMap());
    }

    /** Compute the sync ID for a template (delegates to StateTemplateSyncIds). */
    private static String sid(String name, List<Integer> signals, Long periodMs) {
        return StateTemplateSyncIds.syncId(name, signals, periodMs);
    }

    /** Parse a plan's message bytes into a StateTemplates proto. */
    private static StateTemplatesProto.StateTemplates parse(byte[] msg) throws Exception {
        return StateTemplatesProto.StateTemplates.parseFrom(msg);
    }

    private static final long NOW = 1_000_000L;

    // ── 1. No prior record: all kept templates added ──────────────────────────

    @Test
    public void noRecord_sendsAllKept() throws Exception {
        List<Integer> sigs = Arrays.asList(1, 2);
        StateTemplateSync.Desired d = desire("t1", sigs, 5000L, false, 0L);

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(d),
                Collections.emptySet(),
                "manifest-v1",
                null,
                NOW);

        assertNotNull("message must be non-null on first contact", plan.message);
        StateTemplatesProto.StateTemplates st = parse(plan.message);
        assertEquals(1, st.getStateTemplatesToAddCount());
        assertEquals(0, st.getStateTemplateSyncIdsToRemoveCount());
        assertEquals("manifest-v1", st.getDecoderManifestSyncId());

        String expectedId = sid("t1", sigs, 5000L);
        assertEquals(expectedId, st.getStateTemplatesToAdd(0).getStateTemplateSyncId());

        // kept and syncIdByName populated
        assertEquals(1, plan.kept.size());
        assertEquals("t1", plan.kept.get(0).name);
        assertEquals(expectedId, plan.syncIdByName.get("t1"));

        // next record
        assertEquals(1, plan.next.unconfirmedSends);
        assertEquals(NOW, plan.next.lastSentAt);
        assertEquals("manifest-v1", plan.next.lastSentManifest);
        assertTrue(plan.next.sent.containsKey(expectedId));
    }

    // ── 2. Held == kept, same manifest: no send ──────────────────────────────

    @Test
    public void heldEqualsKept_noSend() {
        List<Integer> sigs = Arrays.asList(1, 2);
        String id = sid("t1", sigs, null);

        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 100_000L, NOW - 100_000L, "manifest-v1",
                Collections.singleton(id), NOW - 200_000L, 0,
                Collections.emptyMap());

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t1", sigs, null, false, 0L)),
                Collections.singleton(id),
                "manifest-v1",
                prev,
                NOW);

        assertNull("no send needed when held == kept and manifest unchanged", plan.message);
        assertEquals(0, plan.next.unconfirmedSends);
    }

    // ── 3. New template not held: added in diff ──────────────────────────────

    @Test
    public void newTemplate_added() throws Exception {
        List<Integer> sigs = Arrays.asList(3);
        StateTemplateSync.SyncRecord prev = emptyPrevious("manifest-v1");
        // simulate car holds nothing, 60 s since last send
        StateTemplateSync.SyncRecord prevSent = new StateTemplateSync.SyncRecord(
                NOW - 60_000L, NOW - 60_000L, "manifest-v1",
                Collections.emptySet(), 0L, 0, Collections.emptyMap());

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t2", sigs, null, false, 0L)),
                Collections.emptySet(),
                "manifest-v1",
                prevSent,
                NOW);

        assertNotNull(plan.message);
        StateTemplatesProto.StateTemplates st = parse(plan.message);
        assertEquals(1, st.getStateTemplatesToAddCount());
    }

    // ── 4. Remove held template no longer in desired ─────────────────────────

    @Test
    public void removedTemplate_appearsInRemoveList() throws Exception {
        List<Integer> sigs = Arrays.asList(1);
        String removedId = sid("old-t", sigs, null);

        // Car holds old-t; desired is now empty → remove
        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 60_000L, NOW - 60_000L, "manifest-v1",
                Collections.singleton(removedId), 0L, 0, Collections.emptyMap());

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.emptyList(),
                Collections.singleton(removedId),
                "manifest-v1",
                prev,
                NOW);

        assertNotNull(plan.message);
        StateTemplatesProto.StateTemplates st = parse(plan.message);
        assertEquals(0, st.getStateTemplatesToAddCount());
        assertEquals(1, st.getStateTemplateSyncIdsToRemoveCount());
        assertEquals(removedId, st.getStateTemplateSyncIdsToRemove(0));
    }

    // ── 5. Manifest change → re-add ALL kept, same IDs (M1 mutant catcher) ──

    @Test
    public void manifestChange_reAddsAllKept_sameIds() throws Exception {
        List<Integer> sigs = Arrays.asList(1, 2);
        String id1 = sid("t1", sigs, 5000L);
        String id2 = sid("t2", Arrays.asList(3), null);

        // Car already holds both IDs; manifest changes.
        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 60_000L, NOW - 60_000L, "manifest-v1",
                new HashSet<>(Arrays.asList(id1, id2)), 0L, 0,
                Collections.emptyMap());

        Set<String> checkinDocs = new HashSet<>(Arrays.asList(id1, id2));
        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Arrays.asList(
                        desire("t1", sigs, 5000L, false, 100L),
                        desire("t2", Arrays.asList(3), null, false, 200L)),
                checkinDocs,
                "manifest-v2",   // manifest changed
                prev,
                NOW);

        // M1 mutant: only-missing re-added → add set would be empty → no send
        // Correct code: re-add all → non-empty add → send
        assertNotNull("manifest change must trigger a re-send of all kept templates", plan.message);

        StateTemplatesProto.StateTemplates st = parse(plan.message);
        // Both templates re-added with the same IDs
        assertEquals(2, st.getStateTemplatesToAddCount());
        Set<String> addedSids = new HashSet<>();
        for (int i = 0; i < st.getStateTemplatesToAddCount(); i++) {
            addedSids.add(st.getStateTemplatesToAdd(i).getStateTemplateSyncId());
        }
        assertTrue(addedSids.contains(id1));
        assertTrue(addedSids.contains(id2));

        // IDs unchanged across manifest swap (spec § D2)
        assertEquals(id1, plan.syncIdByName.get("t1"));
        assertEquals(id2, plan.syncIdByName.get("t2"));

        // No removes (the IDs are still kept)
        assertEquals(0, st.getStateTemplateSyncIdsToRemoveCount());
        assertEquals("manifest-v2", st.getDecoderManifestSyncId());
    }

    // ── 6. 15 s cooldown ─────────────────────────────────────────────────────

    @Test
    public void cooldown_suppressesSend() {
        List<Integer> sigs = Arrays.asList(1);
        // Car holds nothing; a send happened 10 s ago (< 15 s threshold)
        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 10_000L, NOW - 10_000L, "manifest-v1",
                Collections.emptySet(), 0L, 1, Collections.emptyMap());

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t1", sigs, null, false, 0L)),
                Collections.emptySet(),
                "manifest-v1",
                prev,
                NOW);

        assertNull("send must be suppressed within the 15 s cooldown", plan.message);
    }

    @Test
    public void cooldown_permitsAfter15s() throws Exception {
        List<Integer> sigs = Arrays.asList(1);
        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 20_000L, NOW - 20_000L, "manifest-v1",
                Collections.emptySet(), 0L, 1, Collections.emptyMap());

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t1", sigs, null, false, 0L)),
                Collections.emptySet(),
                "manifest-v1",
                prev,
                NOW);

        assertNotNull("send must be allowed after 15 s cooldown", plan.message);
    }

    // ── 7. Back-off after 3 unconfirmed sends (M4 mutant catcher) ───────────

    @Test
    public void backoff_suppressesSendAt3Unconfirmed() {
        List<Integer> sigs = Arrays.asList(1);
        // 3 unconfirmed sends; 60 s since last send (between 15 s and 5 min)
        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 60_000L, NOW - 60_000L, "manifest-v1",
                Collections.emptySet(), 0L,
                StateTemplateSync.BACKOFF_THRESHOLD,  // 3
                Collections.emptyMap());

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t1", sigs, null, false, 0L)),
                Collections.emptySet(),
                "manifest-v1",
                prev,
                NOW);

        // M4 mutant: no back-off → message non-null
        assertNull("send must be suppressed during back-off (< 5 min)", plan.message);
    }

    @Test
    public void backoff_permitsAfter5min() throws Exception {
        List<Integer> sigs = Arrays.asList(1);
        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 310_000L, NOW - 310_000L, "manifest-v1",
                Collections.emptySet(), 0L,
                StateTemplateSync.BACKOFF_THRESHOLD,
                Collections.emptyMap());

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t1", sigs, null, false, 0L)),
                Collections.emptySet(),
                "manifest-v1",
                prev,
                NOW);

        assertNotNull("send must resume after 5 min back-off window", plan.message);
    }

    // ── 8. version = max(now, lastVersion+1) — M2 mutant catcher ────────────

    @Test
    public void version_usesMaxNowAndLastVersionPlusOne() throws Exception {
        List<Integer> sigs = Arrays.asList(1);
        long lastVersion = NOW + 500_000L;  // clock went backwards relative to lastVersion
        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                lastVersion, NOW - 60_000L, "manifest-v1",
                Collections.emptySet(), 0L, 0, Collections.emptyMap());

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t1", sigs, null, false, 0L)),
                Collections.emptySet(),
                "manifest-v1",
                prev,
                NOW);

        assertNotNull(plan.message);
        long version = parse(plan.message).getVersion();

        // M2 mutant: version = now → version would be NOW (< lastVersion+1)
        // Correct: max(NOW, lastVersion+1) = lastVersion+1
        long expected = lastVersion + 1;
        assertEquals("version must be max(now, lastVersion+1)", expected, version);
        assertEquals("SyncRecord.lastVersion must match message version", expected,
                plan.next.lastVersion);
    }

    // ── 9. Empty diff not sent — M3 mutant catcher ───────────────────────────

    @Test
    public void emptyDiff_notSent() {
        // desired empty, no held templates, no record → all sets empty → empty diff
        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.emptyList(),
                Collections.emptySet(),
                "manifest-v1",
                null,
                NOW);

        // M3 mutant: would send an empty StateTemplates message
        assertNull("empty diff (no add, no remove) must not be sent", plan.message);
    }

    @Test
    public void emptyDiff_manifestChange_emptyDesired() {
        // manifest changed but desired still empty → add = {} remove = {} → no send
        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 60_000L, NOW - 60_000L, "manifest-v1",
                Collections.emptySet(), 0L, 0, Collections.emptyMap());

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.emptyList(),
                Collections.emptySet(),
                "manifest-v2",
                prev,
                NOW);

        assertNull("empty desired set with manifest change must not produce a send", plan.message);
    }

    // ── 10. Cap order: built-ins first, then assignedAt, ties by name (M5) ──

    @Test
    public void capOrder_builtInsFirst() {
        // 21 templates: 1 built-in + 20 non-built-in → built-in must be kept, 21st non-built-in dropped
        List<StateTemplateSync.Desired> desired = new ArrayList<>();
        desired.add(desire("builtin-a", Arrays.asList(100), 5000L, true, 999L)); // built-in with large assignedAt

        for (int i = 1; i <= 20; i++) {
            desired.add(desire("non-" + i, Arrays.asList(i), null, false, (long) i));
        }
        // 21 total: built-in + 20 non-built-ins; cap is 20

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                desired,
                Collections.emptySet(),
                "manifest-v1",
                null,
                NOW);

        // M5 mutant: built-ins last → built-in lands at position 21 and is dropped
        assertEquals("built-in must be kept despite large assignedAt", 1,
                plan.kept.stream().filter(d -> d.builtIn).count());
        assertFalse("built-in must not appear in notSent", plan.notSent.containsKey("builtin-a"));

        // The 20th non-built-in (highest assignedAt = 20) should be dropped
        assertEquals(1, plan.notSent.size());
        assertTrue("last non-built-in must be not-sent", plan.notSent.containsKey("non-20"));
    }

    @Test
    public void capOrder_nonBuiltIn_sortedByAssignedAt() {
        // Among non-built-ins: older assignedAt wins; ties broken by name
        StateTemplateSync.Desired early = desire("b-early", Arrays.asList(1), null, false, 1000L);
        StateTemplateSync.Desired late  = desire("a-late",  Arrays.asList(2), null, false, 2000L);
        StateTemplateSync.Desired tie1  = desire("aaa",     Arrays.asList(3), null, false, 3000L);
        StateTemplateSync.Desired tie2  = desire("zzz",     Arrays.asList(4), null, false, 3000L);

        // Fill to exactly 20 to avoid cap eviction
        List<StateTemplateSync.Desired> desired = new ArrayList<>(
                Arrays.asList(late, early, tie2, tie1));
        for (int i = 5; i <= 20; i++) {
            desired.add(desire("pad-" + i, Arrays.asList(i + 100), null, false, 9000L + i));
        }

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                desired, Collections.emptySet(), "manifest-v1", null, NOW);

        assertEquals(0, plan.notSent.size());
        // first two kept should be early (1000) then late (2000)
        assertEquals("b-early", plan.kept.get(0).name);
        assertEquals("a-late",  plan.kept.get(1).name);
        // ties at 3000: "aaa" before "zzz"
        assertEquals("aaa", plan.kept.get(2).name);
        assertEquals("zzz", plan.kept.get(3).name);
    }

    // ── 11. Held set filtered to lks: prefix only — M6 mutant catcher ────────

    @Test
    public void heldSet_onlyLksPrefix() throws Exception {
        List<Integer> sigs = Arrays.asList(1);
        String lksId = sid("t1", sigs, null);

        // checkinDocs contains a campaign ID and an lks: ID
        Set<String> checkinDocs = new HashSet<>(Arrays.asList(
                "cms-campaign-sync@abc123",   // non-lks campaign document
                lksId                         // lks: template
        ));

        // desired has exactly t1 — its sync ID matches lksId
        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 60_000L, NOW - 60_000L, "manifest-v1",
                Collections.singleton(lksId), 0L, 0, Collections.emptyMap());

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t1", sigs, null, false, 0L)),
                checkinDocs,
                "manifest-v1",
                prev,
                NOW);

        // M6 mutant: held includes campaign ID → held ≠ keptIds → remove sent
        // Correct: held = {lksId} == keptIds → no send
        assertNull("campaign docs must not be treated as held LKS IDs", plan.message);
        assertEquals(0, plan.next.unconfirmedSends);
    }

    // ── 12. heldSince tracking ───────────────────────────────────────────────

    @Test
    public void heldSince_setWhenHeldBecomesNonEmpty() {
        List<Integer> sigs = Arrays.asList(1);
        String lksId = sid("t1", sigs, null);

        // Previous: held was empty
        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 60_000L, NOW - 60_000L, "manifest-v1",
                Collections.emptySet(), 0L, 0, Collections.emptyMap());

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t1", sigs, null, false, 0L)),
                Collections.singleton(lksId),   // car now holds lksId
                "manifest-v1",
                prev,
                NOW);

        assertEquals("heldSince must be set to now when held transitions from empty",
                NOW, plan.next.heldSince);
    }

    @Test
    public void heldSince_notChangedWhenAlreadyNonEmpty() {
        List<Integer> sigs = Arrays.asList(1);
        String lksId = sid("t1", sigs, null);
        long originalHeldSince = NOW - 500_000L;

        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 60_000L, NOW - 60_000L, "manifest-v1",
                Collections.singleton(lksId), originalHeldSince, 0,
                Collections.emptyMap());

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t1", sigs, null, false, 0L)),
                Collections.singleton(lksId),
                "manifest-v1",
                prev,
                NOW);

        assertEquals("heldSince must be preserved when held is already non-empty",
                originalHeldSince, plan.next.heldSince);
    }

    // ── 13. unconfirmedSends: +1 on send, 0 when held == kept ────────────────

    @Test
    public void unconfirmedSends_incrementOnSend() {
        List<Integer> sigs = Arrays.asList(1);
        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 60_000L, NOW - 60_000L, "manifest-v1",
                Collections.emptySet(), 0L, 1, Collections.emptyMap());

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t1", sigs, null, false, 0L)),
                Collections.emptySet(),
                "manifest-v1",
                prev,
                NOW);

        assertNotNull(plan.message);
        assertEquals(2, plan.next.unconfirmedSends);
    }

    @Test
    public void unconfirmedSends_resetWhenHeldEqualsKept() {
        List<Integer> sigs = Arrays.asList(1);
        String lksId = sid("t1", sigs, null);

        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 60_000L, NOW - 60_000L, "manifest-v1",
                Collections.emptySet(), 0L, 2, Collections.emptyMap());

        // Car now holds the right ID
        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t1", sigs, null, false, 0L)),
                Collections.singleton(lksId),
                "manifest-v1",
                prev,
                NOW);

        assertEquals("unconfirmedSends must reset to 0 when held == kept",
                0, plan.next.unconfirmedSends);
    }

    // ── 14. sent map eviction ────────────────────────────────────────────────

    @Test
    public void sentMap_evictsOldEntries() {
        List<Integer> sigs = Arrays.asList(1);
        String oldId = sid("old", sigs, null);
        String recentId = sid("recent", Arrays.asList(2), null);

        long old25hAgo    = NOW - 25 * 3_600_000L;
        long recent1hAgo  = NOW - 3_600_000L;

        Map<String, StateTemplateSync.SentEntry> prevSent = new LinkedHashMap<>();
        prevSent.put(oldId,    new StateTemplateSync.SentEntry("old",    sigs, "manifest-v1", old25hAgo));
        prevSent.put(recentId, new StateTemplateSync.SentEntry("recent", Arrays.asList(2), "manifest-v1", recent1hAgo));

        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 60_000L, NOW - 60_000L, "manifest-v1",
                Collections.emptySet(), 0L, 0, prevSent);

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.emptyList(),       // no desired → nothing kept or held
                Collections.emptySet(),
                "manifest-v1",
                prev,
                NOW);

        assertNull(plan.message);  // empty diff, no send
        assertFalse("entry older than 24h must be evicted", plan.next.sent.containsKey(oldId));
        assertTrue("entry within 24h must be retained", plan.next.sent.containsKey(recentId));
    }

    @Test
    public void sentMap_keepsSentEntriesForKeptIds() {
        List<Integer> sigs = Arrays.asList(1);
        String id = sid("t1", sigs, null);
        long old25hAgo = NOW - 25 * 3_600_000L;

        Map<String, StateTemplateSync.SentEntry> prevSent = new LinkedHashMap<>();
        prevSent.put(id, new StateTemplateSync.SentEntry("t1", sigs, "manifest-v1", old25hAgo));

        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 60_000L, NOW - 60_000L, "manifest-v1",
                Collections.singleton(id), 0L, 0, prevSent);

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t1", sigs, null, false, 0L)),
                Collections.singleton(id),  // held == kept → no send
                "manifest-v1",
                prev,
                NOW);

        assertNull(plan.message);
        // kept ID must be retained despite age > 24h
        assertTrue("kept ID must stay in sent map despite being >24h old",
                plan.next.sent.containsKey(id));
    }

    // ── 15. notSent in Plan ──────────────────────────────────────────────────

    @Test
    public void notSent_populatedForCappedTemplates() {
        List<StateTemplateSync.Desired> desired = new ArrayList<>();
        for (int i = 1; i <= 21; i++) {
            desired.add(desire("t" + i, Arrays.asList(i), null, false, (long) i));
        }

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                desired, Collections.emptySet(), "manifest-v1", null, NOW);

        assertEquals(1, plan.notSent.size());
        // t21 has the highest assignedAt (21) → dropped
        assertTrue(plan.notSent.containsKey("t21"));
        assertTrue(plan.notSent.get("t21").contains("20"));
    }

    // ── 16. Periodic vs on-change strategy in proto ──────────────────────────

    @Test
    public void periodicStrategy_encodedCorrectly() throws Exception {
        List<Integer> sigs = Arrays.asList(1);
        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("p1", sigs, 10_000L, false, 0L)),
                Collections.emptySet(), "manifest-v1", null, NOW);

        assertNotNull(plan.message);
        StateTemplatesProto.StateTemplateInformation ti =
                parse(plan.message).getStateTemplatesToAdd(0);
        assertTrue(ti.hasPeriodicUpdateStrategy());
        assertEquals(10_000L, ti.getPeriodicUpdateStrategy().getPeriodMs());
    }

    @Test
    public void onChangeStrategy_encodedCorrectly() throws Exception {
        List<Integer> sigs = Arrays.asList(1);
        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("oc1", sigs, null, false, 0L)),
                Collections.emptySet(), "manifest-v1", null, NOW);

        assertNotNull(plan.message);
        StateTemplatesProto.StateTemplateInformation ti =
                parse(plan.message).getStateTemplatesToAdd(0);
        assertTrue(ti.hasOnChangeUpdateStrategy());
    }

    // ── 17. Signal IDs sorted/deduped in proto ───────────────────────────────

    @Test
    public void signalIds_sortedAndDeduped() throws Exception {
        // Raw: [3, 1, 2, 1] → normalised: [1, 2, 3]
        List<Integer> raw = Arrays.asList(3, 1, 2, 1);
        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t-sigs", raw, null, false, 0L)),
                Collections.emptySet(), "manifest-v1", null, NOW);

        assertNotNull(plan.message);
        StateTemplatesProto.StateTemplateInformation ti =
                parse(plan.message).getStateTemplatesToAdd(0);
        assertEquals(Arrays.asList(1, 2, 3),
                new ArrayList<>(ti.getSignalIdsList()));
    }

    // ── 18. SentEntry carries normalised signal IDs and manifest ─────────────

    @Test
    public void sentEntry_carriesNormedSignalsAndManifest() {
        List<Integer> raw = Arrays.asList(3, 1, 2, 1);
        List<Integer> expected = Arrays.asList(1, 2, 3);

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t-entry", raw, 5000L, false, 0L)),
                Collections.emptySet(), "manifest-v1", null, NOW);

        String id = plan.syncIdByName.get("t-entry");
        StateTemplateSync.SentEntry entry = plan.next.sent.get(id);
        assertNotNull(entry);
        assertEquals("manifest-v1", entry.manifest);
        assertEquals(expected, entry.signalIds);
        assertEquals("t-entry", entry.template);
        assertEquals(NOW, entry.sentAt);
    }

    // ── 19. SyncRecord.heldIds stores filtered held set ──────────────────────

    @Test
    public void nextRecord_heldIds_filteredToLks() {
        List<Integer> sigs = Arrays.asList(1);
        String lksId = sid("t1", sigs, null);
        Set<String> checkinDocs = new HashSet<>(Arrays.asList(
                "campaign-id@xyz", lksId));

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t1", sigs, null, false, 0L)),
                checkinDocs,
                "manifest-v1", null, NOW);

        // SyncRecord.heldIds must reflect the filtered lks: set only
        assertEquals(Collections.singleton(lksId), plan.next.heldIds);
    }

    // ── 20. No-send: lastSentManifest, lastSentAt, unconfirmedSends unchanged (R1/R2/R3) ──

    @Test
    public void noSend_cooldownBlocked_preservesLastSentFieldsAndUnconfirmedSends() {
        List<Integer> sigs = Arrays.asList(1);
        // Last send 10 s ago (< 15 s cooldown); manifest also changed, but cooldown wins.
        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 10_000L, NOW - 10_000L, "manifest-v1",
                Collections.emptySet(), 0L, 1, Collections.emptyMap());

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t1", sigs, null, false, 0L)),
                Collections.emptySet(),
                "manifest-v2",   // manifest changed, but send is blocked by cooldown
                prev,
                NOW);

        assertNull("cooldown blocks the send", plan.message);
        // R1 mutant: lastSentManifest advanced to "manifest-v2" even on no-send.
        assertEquals("lastSentManifest must not advance on a blocked no-send",
                "manifest-v1", plan.next.lastSentManifest);
        // R2 mutant: lastSentAt = now on every plan call.
        assertEquals("lastSentAt must not advance on a blocked no-send",
                NOW - 10_000L, plan.next.lastSentAt);
        // R3 mutant: unconfirmedSends incremented even without a send.
        assertEquals("unconfirmedSends must not increment on a blocked no-send",
                1, plan.next.unconfirmedSends);
    }

    // ── 21. Normal diff adds only missing IDs, not all kept (R4) ─────────────

    @Test
    public void normalDiff_addsOnlyMissingIds() throws Exception {
        List<Integer> sigs1 = Arrays.asList(1, 2);
        List<Integer> sigs2 = Arrays.asList(3, 4);
        String id1 = sid("t1", sigs1, null);
        String id2 = sid("t2", sigs2, null);

        // Car holds id1; desired has both t1 and t2; manifest unchanged.
        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 60_000L, NOW - 60_000L, "manifest-v1",
                Collections.singleton(id1), 0L, 0, Collections.emptyMap());

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Arrays.asList(
                        desire("t1", sigs1, null, false, 100L),
                        desire("t2", sigs2, null, false, 200L)),
                Collections.singleton(id1),   // car holds id1 only
                "manifest-v1",
                prev,
                NOW);

        assertNotNull("must send to add id2", plan.message);
        StateTemplatesProto.StateTemplates st = parse(plan.message);
        // R4 mutant: re-adds all kept IDs → 2 adds (id1 + id2).
        // Correct: only add id2 (id1 already held).
        assertEquals("only the missing ID must be added", 1, st.getStateTemplatesToAddCount());
        assertEquals("the added ID must be id2", id2,
                st.getStateTemplatesToAdd(0).getStateTemplateSyncId());
        assertEquals("no IDs must be removed", 0, st.getStateTemplateSyncIdsToRemoveCount());
    }

    // ── 22. After a manifest swap the sent entry carries the new manifest (R5) ──

    @Test
    public void manifestSwap_sentEntryCarriesNewManifest() {
        List<Integer> sigs = Arrays.asList(1, 2);
        String id = sid("t1", sigs, 5000L);

        // Previous: id was sent with manifest-v1 and the car holds it.
        Map<String, StateTemplateSync.SentEntry> prevSent = new LinkedHashMap<>();
        prevSent.put(id, new StateTemplateSync.SentEntry("t1", sigs, "manifest-v1",
                NOW - 60_000L));
        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 60_000L, NOW - 60_000L, "manifest-v1",
                Collections.singleton(id), 0L, 0, prevSent);

        // Manifest changes to v2; car still holds id from the old manifest.
        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t1", sigs, 5000L, false, 0L)),
                Collections.singleton(id),
                "manifest-v2",   // manifest changed
                prev,
                NOW);

        assertNotNull("manifest change must trigger a re-send", plan.message);
        StateTemplateSync.SentEntry entry = plan.next.sent.get(id);
        assertNotNull("sent entry must exist after the re-send", entry);
        // R5 mutant: sent entry keeps old manifest ("manifest-v1").
        // Correct: a fresh SentEntry is written with the manifest of the send.
        assertEquals("sent entry must carry the new manifest after a manifest swap",
                "manifest-v2", entry.manifest);
    }

    // ── 23. Held-only IDs older than 24 h are retained in the sent map (R6) ──

    @Test
    public void sentMap_keepsHeldOnlyIdsOlderThan24h() throws Exception {
        List<Integer> sigs = Arrays.asList(99);
        String heldOnlyId = sid("old-held", sigs, null);

        long old25hAgo = NOW - 25L * 3_600_000L;

        Map<String, StateTemplateSync.SentEntry> prevSent = new LinkedHashMap<>();
        prevSent.put(heldOnlyId, new StateTemplateSync.SentEntry(
                "old-held", sigs, "manifest-v1", old25hAgo));

        // Car holds heldOnlyId; it is no longer in desired → will be removed.
        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - 60_000L, NOW - 60_000L, "manifest-v1",
                Collections.singleton(heldOnlyId), 0L, 0, prevSent);

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.emptyList(),           // desired is empty
                Collections.singleton(heldOnlyId), // car still holds the old ID
                "manifest-v1",
                prev,
                NOW);

        assertNotNull("remove diff must be sent", plan.message);
        // R6 mutant: drops held-only IDs older than 24 h → heldOnlyId gone from sent map.
        // Correct: heldIds.contains(sid) retains entries for IDs the car still holds.
        assertTrue("held-only ID older than 24 h must be retained in sent map",
                plan.next.sent.containsKey(heldOnlyId));
    }

    // ── 24. Cooldown boundary is >= not > (R7) ───────────────────────────────

    @Test
    public void cooldown_exactBoundaryPermitsSend() throws Exception {
        List<Integer> sigs = Arrays.asList(1);
        // Last send was exactly MIN_SEND_INTERVAL_MS milliseconds ago.
        StateTemplateSync.SyncRecord prev = new StateTemplateSync.SyncRecord(
                NOW - StateTemplateSync.MIN_SEND_INTERVAL_MS,
                NOW - StateTemplateSync.MIN_SEND_INTERVAL_MS,
                "manifest-v1",
                Collections.emptySet(), 0L, 0, Collections.emptyMap());

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t1", sigs, null, false, 0L)),
                Collections.emptySet(),
                "manifest-v1",
                prev,
                NOW);

        // R7 mutant: > instead of >= → boundary rejected → null.
        // Correct: sinceLastSend == MIN_SEND_INTERVAL_MS satisfies >=.
        assertNotNull("send must be allowed at exactly the cooldown boundary", plan.message);
    }

    // ── 25. Decodable filter: no decodable signal → notSent (A-W1) ───────────

    @Test
    public void decodableFilter_noDecodableSignal_notSent() {
        List<Integer> sigs = Arrays.asList(10, 20);   // neither 10 nor 20 is decodable
        Set<Integer> decodable = new HashSet<>(Arrays.asList(1, 2, 3));

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t-undecodable", sigs, null, false, 0L)),
                Collections.emptySet(),
                "manifest-v1",
                decodable,
                null,
                NOW);

        // Template with no decodable signal must be in notSent, not kept.
        assertTrue("template with no decodable signal must be in notSent",
                plan.notSent.containsKey("t-undecodable"));
        assertEquals("no signal in this car's decoder manifest",
                plan.notSent.get("t-undecodable"));
        assertTrue("template must not appear in kept",
                plan.kept.stream().noneMatch(d -> d.name.equals("t-undecodable")));
        assertNull("no message when nothing to send", plan.message);
    }

    // ── 26. Decodable filter does not count toward the per-car cap (A-W1) ─────

    @Test
    public void decodableFilter_doesNotCountTowardCap() {
        // 2 undecodable templates with LOW assignedAt (without filter they would
        // crowd 2 decodable templates out of the cap).
        List<StateTemplateSync.Desired> desired = new ArrayList<>();
        Set<Integer> decodable = new HashSet<>();

        desired.add(desire("undecodable-a", Arrays.asList(100), null, false, 0L));
        desired.add(desire("undecodable-b", Arrays.asList(101), null, false, 1L));

        for (int i = 1; i <= 20; i++) {
            desired.add(desire("t" + i, Arrays.asList(i), null, false, (long)(i + 1)));
            decodable.add(i);
        }
        // decodable = {1..20}; undecodable have signals {100, 101}

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                desired,
                Collections.emptySet(),
                "manifest-v1",
                decodable,
                null,
                NOW);

        // All 20 decodable templates must be kept; the 2 undecodable go to notSent.
        assertEquals("all 20 decodable templates must be kept", 20, plan.kept.size());
        // Decodable filter mutant: undecodable go through the cap instead, crowding
        // out t19/t20 → "undecodable-a" ends up in kept, not notSent.
        assertTrue("undecodable-a must be in notSent",
                plan.notSent.containsKey("undecodable-a"));
        assertTrue("undecodable-b must be in notSent",
                plan.notSent.containsKey("undecodable-b"));
        assertEquals("no signal in this car's decoder manifest",
                plan.notSent.get("undecodable-a"));
        // No decodable template must have been squeezed out.
        for (int i = 1; i <= 20; i++) {
            assertFalse("t" + i + " must be kept (not in notSent)",
                    plan.notSent.containsKey("t" + i));
        }
    }

    // ── 27. syncId exception → that template to notSent; others unaffected ───

    @Test
    public void syncIdException_perTemplate_toNotSent() throws Exception {
        List<Integer> sigs = Arrays.asList(1);
        // t-bad: periodMs = 500 ms < MIN_PERIOD_MS (1 000) → syncId throws.
        // t-good: valid config → must be kept and sent.
        StateTemplateSync.Desired bad  = desire("t-bad",  sigs,  500L, false, 100L);
        StateTemplateSync.Desired good = desire("t-good", sigs, 5000L, false, 200L);

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Arrays.asList(bad, good),
                Collections.emptySet(),
                "manifest-v1",
                null,
                NOW);

        // t-bad must land in notSent with the exception's message.
        assertTrue("template with bad periodMs must be in notSent",
                plan.notSent.containsKey("t-bad"));
        assertTrue("notSent reason must name the bad periodMs",
                plan.notSent.get("t-bad").contains("periodMs") ||
                plan.notSent.get("t-bad").contains("period"));

        // t-good must be kept and produce a message.
        assertTrue("valid template must be in kept",
                plan.kept.stream().anyMatch(d -> d.name.equals("t-good")));
        assertNotNull("valid template must be sent", plan.message);
        StateTemplatesProto.StateTemplates st = parse(plan.message);
        assertEquals("only the valid template must be in the add list",
                1, st.getStateTemplatesToAddCount());
    }

    // ── 28. syncId exception before cap: bad template must not take a cap slot ──

    @Test
    public void syncIdException_beforeCap_doesNotConsumeCapSlot() {
        // 19 valid templates (assignedAt=1..19), 1 bad at assignedAt=20
        // (periodMs=500 < MIN_PERIOD_MS → syncId throws), then 1 more valid at
        // assignedAt=21.  The bad one must NOT take a cap slot: all 20 valid ones kept.
        List<StateTemplateSync.Desired> desired = new ArrayList<>();
        for (int i = 1; i <= 19; i++) {
            desired.add(desire("valid-" + i, Arrays.asList(i), 5000L, false, (long) i));
        }
        desired.add(desire("bad-20", Arrays.asList(50), 500L, false, 20L));
        desired.add(desire("valid-21", Arrays.asList(21), 5000L, false, 21L));

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                desired,
                Collections.emptySet(),
                "manifest-v1",
                null,
                NOW);

        // The bad template is in notSent with its error reason.
        assertTrue("bad template must be in notSent", plan.notSent.containsKey("bad-20"));
        // All 20 valid templates must be kept (bad does not take a cap slot).
        assertEquals("all 20 valid templates must be kept", 20, plan.kept.size());
        // valid-21 must not be squeezed out.
        assertTrue("valid-21 must be in kept",
                plan.kept.stream().anyMatch(d -> d.name.equals("valid-21")));
        assertFalse("valid-21 must not be in notSent",
                plan.notSent.containsKey("valid-21"));
        // Exactly 1 entry in notSent: the bad template.
        assertEquals("exactly the bad template must be in notSent", 1, plan.notSent.size());
    }

    // ── Held signals (prompt 311): a template naming 4464 is not sent ─────────

    @Test
    public void heldSignal_templateNotSent_othersKept() {
        Set<Integer> decodable = new HashSet<>(Arrays.asList(1, 2, 4464));
        List<StateTemplateSync.Desired> desired = new ArrayList<>();
        desired.add(desire("t-held", Arrays.asList(1, 4464), null, false, 0L));
        desired.add(desire("t-ok", Arrays.asList(1, 2), null, false, 1L));

        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                desired, Collections.emptySet(), "manifest-v1", decodable, null, NOW);

        assertTrue("template naming held 4464 must be in notSent", plan.notSent.containsKey("t-held"));
        assertTrue(plan.notSent.get("t-held").startsWith("signal 4464 is on hold"));
        assertEquals(1, plan.kept.size());
        assertEquals("t-ok", plan.kept.get(0).name);
    }

    @Test
    public void heldSignal_withoutDecodableFilter_stillNotSent() {
        StateTemplateSync.Plan plan = StateTemplateSync.plan(
                Collections.singletonList(desire("t-held", Arrays.asList(4464), null, false, 0L)),
                Collections.emptySet(), "manifest-v1", null, null, NOW);
        assertTrue(plan.notSent.containsKey("t-held"));
        assertTrue(plan.kept.isEmpty());
    }
}
