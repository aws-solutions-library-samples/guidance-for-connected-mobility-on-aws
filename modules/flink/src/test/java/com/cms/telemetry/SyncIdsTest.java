package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.CollectionScheme;
import com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.TimeBasedCollectionScheme;
import com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.ConditionBasedCollectionScheme;
import com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.SignalInformation;
import com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.FetchInformation;
import com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.TimeBasedFetchConfig;
import com.amazonaws.iot.autobahn.schemas.CommonTypes.ConditionNode;
import org.junit.Test;

import static org.junit.Assert.*;

/**
 * Tests for {@link SyncIds}.
 *
 * Key invariants:
 *  1. Same scheme content → same ID (deterministic).
 *  2. Any change to the scheme fields (signals, period, decoder manifest,
 *     fetch entries, trigger mode, minimum interval) → new ID.
 *  3. The {@code campaign_sync_id} field is excluded from the hash — changing it
 *     does NOT change the ID.
 *  4. {@link SyncIds#baseName} and {@link SyncIds#tag} split at the LAST {@code @}.
 *  5. The hash of one fixed scheme is pinned to catch serialiser drift.
 */
public class SyncIdsTest {

    // ── Fixed reference scheme ────────────────────────────────────────────────

    /**
     * Builds the fixed reference scheme used for the pinned-hash test.
     * This scheme is intentionally minimal and stable — do not add fields to it.
     */
    private static CollectionScheme fixedScheme() {
        return CollectionScheme.newBuilder()
                .setDecoderManifestSyncId("meridian-azimuth-v1@d709385d19c5")
                .setStartTimeMsEpoch(0)
                .setExpiryTimeMsEpoch(Long.MAX_VALUE)
                .setTimeBasedCollectionScheme(
                        TimeBasedCollectionScheme.newBuilder()
                                .setTimeBasedCollectionSchemePeriodMs(30000)
                                .build())
                .addSignalInformation(
                        SignalInformation.newBuilder()
                                .setSignalId(1)
                                .setSampleBufferSize(1)
                                .setMinimumSamplePeriodMs(0)
                                .setFixedWindowPeriodMs(0)
                                .build())
                .build();
    }

    /** Builds a minimal condition tree (signal(40) > 0.3) for use in CONDITION_BASED tests. */
    private static ConditionNode sampleConditionTree() {
        return ConditionNode.newBuilder()
                .setNodeOperator(
                        ConditionNode.NodeOperator.newBuilder()
                                .setOperator(ConditionNode.NodeOperator.Operator.COMPARE_BIGGER)
                                .setLeftChild(ConditionNode.newBuilder().setNodeSignalId(40))
                                .setRightChild(ConditionNode.newBuilder().setNodeDoubleValue(0.3)))
                .build();
    }

    // ── Pinned hash ───────────────────────────────────────────────────────────

    /**
     * The hash of {@link #fixedScheme()} (campaign_sync_id cleared) must remain
     * stable across builds. If this test fails after a serialiser change the
     * pinned value must be deliberately updated — that is a signal to review
     * whether FWE on-car state has been invalidated.
     */
    @Test
    public void testPinnedHash() {
        String id = SyncIds.schemeSyncId("cms-gps-30s", fixedScheme());
        assertEquals("Pinned hash changed — confirm serialiser drift is intentional",
                     "cms-gps-30s@52d3a9a08c33", id);
    }

    // ── Determinism ───────────────────────────────────────────────────────────

    @Test
    public void testSameContentSameId() {
        CollectionScheme a = fixedScheme();
        CollectionScheme b = fixedScheme().toBuilder().build(); // independent copy
        assertEquals(SyncIds.schemeSyncId("campaign", a),
                     SyncIds.schemeSyncId("campaign", b));
    }

    // ── Sensitivity to scheme fields ──────────────────────────────────────────

    @Test
    public void testDifferentPeriodDifferentId() {
        CollectionScheme a = fixedScheme();
        CollectionScheme b = fixedScheme().toBuilder()
                .setTimeBasedCollectionScheme(
                        TimeBasedCollectionScheme.newBuilder()
                                .setTimeBasedCollectionSchemePeriodMs(60000)
                                .build())
                .build();
        assertNotEquals("Period change must change the sync ID",
                        SyncIds.schemeSyncId("campaign", a),
                        SyncIds.schemeSyncId("campaign", b));
    }

    @Test
    public void testDifferentSignalInformationDifferentId() {
        CollectionScheme a = fixedScheme();
        CollectionScheme b = fixedScheme().toBuilder()
                .addSignalInformation(
                        SignalInformation.newBuilder()
                                .setSignalId(2)
                                .setSampleBufferSize(1)
                                .build())
                .build();
        assertNotEquals("signal_information change must change the sync ID",
                        SyncIds.schemeSyncId("campaign", a),
                        SyncIds.schemeSyncId("campaign", b));
    }

    @Test
    public void testDifferentDecoderManifestDifferentId() {
        CollectionScheme a = fixedScheme();
        CollectionScheme b = fixedScheme().toBuilder()
                .setDecoderManifestSyncId("meridian-zephyr-v1")
                .build();
        assertNotEquals("decoder_manifest_sync_id change must change the sync ID",
                        SyncIds.schemeSyncId("campaign", a),
                        SyncIds.schemeSyncId("campaign", b));
    }

    @Test
    public void testSignalFetchInformationSensitivity() {
        CollectionScheme a = fixedScheme();
        CollectionScheme b = fixedScheme().toBuilder()
                .addSignalFetchInformation(
                        FetchInformation.newBuilder()
                                .setSignalId(1)
                                .setTimeBased(TimeBasedFetchConfig.newBuilder()
                                        .setExecutionFrequencyMs(30000)
                                        .build())
                                .build())
                .build();
        assertNotEquals("signal_fetch_information change must change the sync ID",
                        SyncIds.schemeSyncId("campaign", a),
                        SyncIds.schemeSyncId("campaign", b));
    }

    @Test
    public void testTriggerModeSensitivity() {
        CollectionScheme a = CollectionScheme.newBuilder()
                .setDecoderManifestSyncId("meridian-azimuth-v1")
                .setStartTimeMsEpoch(0)
                .setExpiryTimeMsEpoch(Long.MAX_VALUE)
                .setConditionBasedCollectionScheme(
                        ConditionBasedCollectionScheme.newBuilder()
                                .setConditionMinimumIntervalMs(1000)
                                .setConditionTriggerMode(
                                        ConditionBasedCollectionScheme.ConditionTriggerMode
                                                .TRIGGER_ONLY_ON_RISING_EDGE)
                                .setConditionTree(sampleConditionTree())
                                .build())
                .addSignalInformation(
                        SignalInformation.newBuilder().setSignalId(40).setSampleBufferSize(1).build())
                .build();
        CollectionScheme b = a.toBuilder()
                .setConditionBasedCollectionScheme(
                        a.getConditionBasedCollectionScheme().toBuilder()
                                .setConditionTriggerMode(
                                        ConditionBasedCollectionScheme.ConditionTriggerMode
                                                .TRIGGER_ALWAYS)
                                .build())
                .build();
        assertNotEquals("Trigger mode change must change the sync ID",
                        SyncIds.schemeSyncId("campaign", a),
                        SyncIds.schemeSyncId("campaign", b));
    }

    @Test
    public void testMinimumIntervalSensitivity() {
        CollectionScheme a = CollectionScheme.newBuilder()
                .setDecoderManifestSyncId("meridian-azimuth-v1")
                .setStartTimeMsEpoch(0)
                .setExpiryTimeMsEpoch(Long.MAX_VALUE)
                .setConditionBasedCollectionScheme(
                        ConditionBasedCollectionScheme.newBuilder()
                                .setConditionMinimumIntervalMs(1000)
                                .setConditionTriggerMode(
                                        ConditionBasedCollectionScheme.ConditionTriggerMode
                                                .TRIGGER_ONLY_ON_RISING_EDGE)
                                .setConditionTree(sampleConditionTree())
                                .build())
                .addSignalInformation(
                        SignalInformation.newBuilder().setSignalId(40).setSampleBufferSize(1).build())
                .build();
        CollectionScheme b = a.toBuilder()
                .setConditionBasedCollectionScheme(
                        a.getConditionBasedCollectionScheme().toBuilder()
                                .setConditionMinimumIntervalMs(5000)
                                .build())
                .build();
        assertNotEquals("Minimum interval change must change the sync ID",
                        SyncIds.schemeSyncId("campaign", a),
                        SyncIds.schemeSyncId("campaign", b));
    }

    @Test
    public void testConditionSchemeHashesByContent() {
        CollectionScheme a = CollectionScheme.newBuilder()
                .setDecoderManifestSyncId("meridian-azimuth-v1")
                .setStartTimeMsEpoch(0)
                .setExpiryTimeMsEpoch(Long.MAX_VALUE)
                .setConditionBasedCollectionScheme(
                        ConditionBasedCollectionScheme.newBuilder()
                                .setConditionMinimumIntervalMs(1000)
                                .setConditionTriggerMode(
                                        ConditionBasedCollectionScheme.ConditionTriggerMode.TRIGGER_ONLY_ON_RISING_EDGE)
                                .setConditionTree(
                                        ConditionNode.newBuilder()
                                                .setNodeOperator(
                                                        ConditionNode.NodeOperator.newBuilder()
                                                                .setOperator(ConditionNode.NodeOperator.Operator.COMPARE_BIGGER)
                                                                .setLeftChild(ConditionNode.newBuilder().setNodeSignalId(40))
                                                                .setRightChild(ConditionNode.newBuilder().setNodeDoubleValue(0.3)))
                                                .build())
                                .build())
                .addSignalInformation(SignalInformation.newBuilder().setSignalId(40).setSampleBufferSize(1).build())
                .build();
        CollectionScheme b = a.toBuilder().build();
        assertEquals("Same condition scheme must produce same ID",
                     SyncIds.schemeSyncId("cond-campaign", a),
                     SyncIds.schemeSyncId("cond-campaign", b));

        // Different threshold → different ID
        CollectionScheme c = a.toBuilder()
                .setConditionBasedCollectionScheme(
                        a.getConditionBasedCollectionScheme().toBuilder()
                                .setConditionTree(
                                        ConditionNode.newBuilder()
                                                .setNodeOperator(
                                                        ConditionNode.NodeOperator.newBuilder()
                                                                .setOperator(ConditionNode.NodeOperator.Operator.COMPARE_BIGGER)
                                                                .setLeftChild(ConditionNode.newBuilder().setNodeSignalId(40))
                                                                .setRightChild(ConditionNode.newBuilder().setNodeDoubleValue(0.5)))
                                                .build())
                                .build())
                .build();
        assertNotEquals("Condition-tree change must change the sync ID",
                        SyncIds.schemeSyncId("cond-campaign", a),
                        SyncIds.schemeSyncId("cond-campaign", c));
    }

    // ── campaign_sync_id is excluded from the hash ────────────────────────────

    @Test
    public void testCampaignSyncIdExcluded() {
        CollectionScheme withoutId = fixedScheme();
        CollectionScheme withId    = fixedScheme().toBuilder()
                .setCampaignSyncId("campaign@abc123def456")
                .build();
        assertEquals("campaign_sync_id must not affect the hash",
                     SyncIds.schemeSyncId("campaign", withoutId),
                     SyncIds.schemeSyncId("campaign", withId));
    }

    // ── baseName splits at the LAST @ ─────────────────────────────────────────

    @Test
    public void testBaseNameLastAt() {
        // Single @ — same as first and last
        assertEquals("campaign",   SyncIds.baseName("campaign@abc123def456"));
        // Multiple @s — split at LAST @
        assertEquals("campaign@abc123", SyncIds.baseName("campaign@abc123@extra"));
        // No @ at all
        assertEquals("plain-name", SyncIds.baseName("plain-name"));
        // @ at start — empty base name
        assertEquals("",           SyncIds.baseName("@hash"));
    }

    @Test
    public void testBaseNameMultipleAts() {
        // Must split at LAST @, not first
        assertEquals("a@b", SyncIds.baseName("a@b@c"));
        assertNotEquals("a", SyncIds.baseName("a@b@c")); // first-@ mutant would return "a"
    }

    // ── tag splits at the LAST @ ──────────────────────────────────────────────

    @Test
    public void testTag() {
        // Single @
        assertEquals("abc123def456", SyncIds.tag("campaign@abc123def456"));
        assertNull(SyncIds.tag("plain-name"));
        // Multiple @s — tag is everything after LAST @
        assertEquals("c", SyncIds.tag("a@b@c"));
        // campaign@abc123@extra — tag is "extra"
        assertEquals("extra", SyncIds.tag("campaign@abc123@extra"));
    }

    // ── Name prefix is reflected in the ID ───────────────────────────────────

    @Test
    public void testNamePrefixedInId() {
        String id = SyncIds.schemeSyncId("my-campaign", fixedScheme());
        assertTrue("ID must start with the campaign name", id.startsWith("my-campaign@"));
        assertEquals("my-campaign", SyncIds.baseName(id));
        assertNotNull(SyncIds.tag(id));
        assertEquals(12, SyncIds.tag(id).length());
        assertTrue("Hash must be lowercase hex",
                   SyncIds.tag(id).matches("[0-9a-f]{12}"));
    }
}
