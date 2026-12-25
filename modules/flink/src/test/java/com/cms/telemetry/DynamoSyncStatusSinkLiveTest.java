package com.cms.telemetry;

import com.cms.telemetry.CheckinReconciler.CarState;
import com.cms.telemetry.CheckinReconciler.Status;
import org.junit.After;
import org.junit.Assume;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.util.*;

import static org.junit.Assert.*;

/**
 * Opt-in live DynamoDB test for {@link DynamoSyncStatusSink}
 * (spec 2026-12-01-fwe-campaign-sync-correctness, T5.3 — Group 2+3 live-verification gate).
 *
 * <p>Skipped unless both env vars are set:
 * <ul>
 *   <li>{@code LIVE_TESTS=1} — opt-in guard</li>
 *   <li>{@code LIVE_CAMPAIGNS_TABLE} — table to write to, e.g. {@code cms-staging-campaigns}</li>
 * </ul>
 *
 * <pre>
 * LIVE_TESTS=1 LIVE_CAMPAIGNS_TABLE=cms-staging-campaigns \
 *   mvn -o -q test -Dtest=DynamoSyncStatusSinkLiveTest -DfailIfNoTests=false
 * </pre>
 *
 * <p>Test (a) writes a car status and a row {@code syncId} through {@link DynamoSyncStatusSink}
 * to a scratch row it creates ({@code campaignId = fwe-parity-live-sink-<epoch>},
 * {@code status = SCRATCH}, {@code targetArn = none} so the processor never plans it),
 * reads it back via a consistent {@code GetItem}, and asserts the written fields.
 *
 * <p>Test (b) calls {@code writeCarStatus} with a {@code campaignId} that does not exist
 * and verifies that no item was created — proving the existence condition
 * ({@code attribute_exists(#cid)}) is enforced by the real service, not just the fake.
 *
 * <p>The scratch row is deleted in a {@code @After} method so the check is repeatable
 * and leaves no residue.
 */
public class DynamoSyncStatusSinkLiveTest {

    private static final String REGION = "us-west-2";
    private static final String VIN = "FWE-PARITY-LIVE-TEST";

    private DynamoDbClient ddb;
    private String tableName;
    private String scratchId;      // campaignId for test (a)

    @Before
    public void setUp() {
        Assume.assumeTrue("LIVE_TESTS=1 and LIVE_CAMPAIGNS_TABLE must both be set",
                "1".equals(System.getenv("LIVE_TESTS"))
                && System.getenv("LIVE_CAMPAIGNS_TABLE") != null
                && !System.getenv("LIVE_CAMPAIGNS_TABLE").isEmpty());

        tableName = System.getenv("LIVE_CAMPAIGNS_TABLE");
        ddb = DynamoDbClient.builder()
                .region(Region.of(REGION))
                .build();
        scratchId = "fwe-parity-live-sink-" + System.currentTimeMillis();
    }

    @After
    public void tearDown() {
        if (ddb == null) return;
        try {
            if (scratchId != null) {
                ddb.deleteItem(DeleteItemRequest.builder()
                        .tableName(tableName)
                        .key(Map.of("campaignId", AttributeValue.fromS(scratchId)))
                        .build());
            }
        } catch (Exception e) {
            System.err.println("[live-sink-test] tearDown delete failed (scratch row): " + e.getMessage());
        } finally {
            ddb.close();
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // (a) writeCarStatus + writeRowSyncId round-trip
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void writeCarStatusAndRowSyncIdRoundtrip() {
        // Create the scratch row; targetArn = "none" means the processor will never plan it.
        ddb.putItem(PutItemRequest.builder()
                .tableName(tableName)
                .item(Map.of(
                        "campaignId", AttributeValue.fromS(scratchId),
                        "status",     AttributeValue.fromS("SCRATCH"),
                        "targetArn",  AttributeValue.fromS("none")
                ))
                .build());

        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(ddb, tableName);

        // Row map as the processor would have it (vehicle row).
        Map<String, AttributeValue> rowMap = new LinkedHashMap<>();
        rowMap.put("campaignId", AttributeValue.fromS(scratchId));
        rowMap.put("targetArn",  AttributeValue.fromS("vehicle:" + VIN));

        // ── (a1) writeCarStatus: HEALTHY state, two undecodable signals ───────
        CarState state = new CarState(Status.HEALTHY, "meridian-zephyr-v1@d709385d19c5", 1_700_000_000_000L, null);
        long lastCheckinAt = 1_700_000_000_123L;

        boolean ok = sink.writeCarStatus(rowMap, VIN, state, lastCheckinAt,
                List.of(300, 301), null);
        assertTrue("writeCarStatus must return true for a row that exists", ok);

        Map<String, AttributeValue> item = getItem(scratchId);
        assertNotNull("item must still exist after writeCarStatus", item);
        assertEquals("syncStatus", "HEALTHY",          item.get("syncStatus").s());
        assertEquals("lastCheckinAt", Long.toString(lastCheckinAt), item.get("lastCheckinAt").n());
        assertNotNull("lastSyncedAt written",           item.get("lastSyncedAt"));
        assertEquals("carSyncId", "meridian-zephyr-v1@d709385d19c5", item.get("carSyncId").s());
        assertEquals("carSyncSince", Long.toString(state.carSyncSince), item.get("carSyncSince").n());
        List<AttributeValue> undec = item.get("undecodableSignals").l();
        assertEquals("undecodableSignals count", 2, undec.size());

        // ── (a2) writeRowSyncId: set initial syncId ───────────────────────────
        boolean ok2 = sink.writeRowSyncId(rowMap, "meridian-zephyr-v1@d709385d19c5", System.currentTimeMillis());
        assertTrue("writeRowSyncId must return true for a row that exists", ok2);

        Map<String, AttributeValue> item2 = getItem(scratchId);
        assertEquals("syncId written", "meridian-zephyr-v1@d709385d19c5", item2.get("syncId").s());
        assertNotNull("syncIdSince written", item2.get("syncIdSince"));
        // First write — no previousSyncIds yet
        assertNull("no previousSyncIds on first syncId write", item2.get("previousSyncIds"));

        // ── (a3) writeRowSyncId again: rotates into previousSyncIds ──────────
        rowMap.put("syncId",      AttributeValue.fromS("meridian-zephyr-v1@d709385d19c5"));
        rowMap.put("syncIdSince", item2.get("syncIdSince"));

        sink.writeRowSyncId(rowMap, "meridian-zephyr-v1@newversion111", System.currentTimeMillis() + 1);

        Map<String, AttributeValue> item3 = getItem(scratchId);
        assertEquals("updated syncId", "meridian-zephyr-v1@newversion111", item3.get("syncId").s());
        List<AttributeValue> hist = item3.get("previousSyncIds").l();
        assertFalse("previousSyncIds must be non-empty after second write", hist.isEmpty());
        assertEquals("first history entry is the previous syncId",
                "meridian-zephyr-v1@d709385d19c5", hist.get(0).m().get("syncId").s());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // (c) C2/FG8.4a live gate: 4-arg writeRowSyncId on an `all` row with no syncIdByManifest.
    //     Creates a throwaway `all` row (test- prefix, targetArn=all), writes two bases from the
    //     same stale row map (no syncIdByManifest, as the processor's cache holds it), reads back
    //     and verifies BOTH entries, then deletes the row in finally. Proves the two-step write
    //     (empty-map init, then the nested SET) against real DynamoDB; the single-step
    //     if_not_exists(#m, :fullmap) it replaced would leave only the first base (review g4 c2 W-3).
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void writeRowSyncId_4arg_allRow_noSyncIdByManifest_initSucceeds() {
        String allRowId = "test-fwe-parity-live-sink-allrow-" + System.currentTimeMillis();
        try {
            // Create the `all` row with no syncIdByManifest
            ddb.putItem(PutItemRequest.builder()
                    .tableName(tableName)
                    .item(Map.of(
                            "campaignId", AttributeValue.fromS(allRowId),
                            "status",     AttributeValue.fromS("SCRATCH"),
                            "targetArn",  AttributeValue.fromS("all")
                    ))
                    .build());

            DynamoSyncStatusSink sink = new DynamoSyncStatusSink(ddb, tableName);

            // Row as the processor would see it (no syncIdByManifest)
            Map<String, AttributeValue> rowMap = new LinkedHashMap<>();
            rowMap.put("campaignId", AttributeValue.fromS(allRowId));
            rowMap.put("targetArn",  AttributeValue.fromS("all"));

            boolean ok = sink.writeRowSyncId(rowMap, "meridian-azimuth-v1", "az@live001",
                    System.currentTimeMillis());
            assertTrue("4-arg writeRowSyncId on all row with no syncIdByManifest must return true", ok);

            // Read back and verify syncIdByManifest now has the azimuth entry
            Map<String, AttributeValue> item = getItem(allRowId);
            assertNotNull("item must still exist after 4-arg writeRowSyncId", item);
            AttributeValue sbm = item.get("syncIdByManifest");
            assertNotNull("syncIdByManifest must be present after the init step", sbm);
            assertNotNull("syncIdByManifest must have an entry for azimuth",
                    sbm.m().get("meridian-azimuth-v1"));
            assertEquals("syncId inside syncIdByManifest[azimuth]",
                    "az@live001",
                    sbm.m().get("meridian-azimuth-v1").m().get("syncId").s());

            // Second base from the SAME stale row map (still no syncIdByManifest in it).
            boolean ok2 = sink.writeRowSyncId(rowMap, "meridian-windrose-v1", "wr@live002",
                    System.currentTimeMillis());
            assertTrue("second base on the stale row must return true", ok2);
            Map<String, AttributeValue> item2 = getItem(allRowId);
            Map<String, AttributeValue> sbm2 = item2.get("syncIdByManifest").m();
            assertEquals("first base survives the second write",
                    "az@live001", sbm2.get("meridian-azimuth-v1").m().get("syncId").s());
            assertNotNull("second base must be written (single-step if_not_exists drops it)",
                    sbm2.get("meridian-windrose-v1"));
            assertEquals("wr@live002", sbm2.get("meridian-windrose-v1").m().get("syncId").s());
        } finally {
            try {
                ddb.deleteItem(DeleteItemRequest.builder()
                        .tableName(tableName)
                        .key(Map.of("campaignId", AttributeValue.fromS(allRowId)))
                        .build());
            } catch (Exception e) {
                System.err.println("[live-sink-test] tearDown delete failed (all-row scratch): "
                        + e.getMessage());
            }
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // (b) existence condition: write to a non-existent campaignId
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void existenceConditionPreventsStubbingDeletedRow() {
        // Ghost ID: never inserted into the table.
        String ghostId = "fwe-parity-live-sink-ghost-" + System.currentTimeMillis();

        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(ddb, tableName);
        Map<String, AttributeValue> ghostRow = Map.of(
                "campaignId", AttributeValue.fromS(ghostId),
                "targetArn",  AttributeValue.fromS("vehicle:GHOST1")
        );

        // Must NOT throw; ConditionalCheckFailedException is swallowed.
        CarState state = new CarState(Status.MISSING, null, 0L, "test-no-create");
        boolean ok = sink.writeCarStatus(ghostRow, "GHOST1", state, System.currentTimeMillis(), null, null);
        assertTrue("writeCarStatus swallows ConditionalCheckFailedException and returns true", ok);

        // No item should have been created as a side-effect.
        Map<String, AttributeValue> item = getItem(ghostId);
        assertTrue("existence condition: no stub row created for a ghost campaignId",
                item == null || item.isEmpty());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Helpers
    // ─────────────────────────────────────────────────────────────────────────

    private Map<String, AttributeValue> getItem(String campaignId) {
        GetItemResponse resp = ddb.getItem(GetItemRequest.builder()
                .tableName(tableName)
                .key(Map.of("campaignId", AttributeValue.fromS(campaignId)))
                .consistentRead(true)
                .build());
        return resp.hasItem() ? resp.item() : null;
    }
}
