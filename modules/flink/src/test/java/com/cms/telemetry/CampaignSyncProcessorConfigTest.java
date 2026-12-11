package com.cms.telemetry;

import org.apache.flink.api.java.utils.ParameterTool;
import org.apache.logging.log4j.Level;
import org.apache.logging.log4j.LogManager;
import org.apache.logging.log4j.core.LogEvent;
import org.apache.logging.log4j.core.Logger;
import org.apache.logging.log4j.core.appender.AbstractAppender;
import org.apache.logging.log4j.core.config.Property;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.lang.reflect.Field;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.util.*;

import static org.junit.Assert.*;

/**
 * Tests for CampaignSyncProcessor config reading and sink composition
 * (review-g4-cycle1 C3, W3, S4, S5).
 *
 * <p>C3: decoder-manifest table is read as
 * {@code params.get("DECODER_MANIFEST_TABLE", params.get("decoder.table", ""))}
 * and ensureClients() fails fast when MODEL_MANIFEST_TABLE is set but the decoder
 * or vehicles table is empty.
 *
 * <p>W3: {@link CampaignSyncProcessor.CampaignSyncSink#buildStatusSink} routes writes
 * correctly through the composite and the null-perCarSink fallback.
 *
 * <p>S4: without VEHICLE_CAMPAIGN_STATUS_TABLE, ensureClients logs WARN once.
 *
 * <p>S5: FWE_BASELINE_DECODER_MANIFEST param sets the baseline name used by the
 * resolver and the routing constant; defaults to "cms-fleet-v3".
 */
public class CampaignSyncProcessorConfigTest {

    // ── Log capture ───────────────────────────────────────────────────────────

    static class ListAppender extends AbstractAppender {
        final List<LogEvent> events = new ArrayList<>();
        ListAppender() {
            super("test-cfg-capture", null, null, false, Property.EMPTY_ARRAY);
            start();
        }
        @Override public void append(LogEvent event) { events.add(event.toImmutable()); }
    }

    // ── Reflection helpers ────────────────────────────────────────────────────

    private static void setField(Object target, String name, Object value) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField(name);
        f.setAccessible(true);
        f.set(target, value);
    }

    @SuppressWarnings("unchecked")
    private static <T> T getField(Object target, String name) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField(name);
        f.setAccessible(true);
        return (T) f.get(target);
    }

    private static void invokeEnsureClients(CampaignSyncProcessor.CampaignSyncSink sink)
            throws Exception {
        Method m = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredMethod("ensureClients");
        m.setAccessible(true);
        try {
            m.invoke(sink);
        } catch (InvocationTargetException e) {
            if (e.getCause() != null) throw (Exception) e.getCause();
            throw e;
        }
    }

    private static CampaignSyncProcessor.CampaignSyncSink makeSink(String campaigns) {
        return new CampaignSyncProcessor.CampaignSyncSink(
                campaigns, "test-bucket", "us-east-2", "", "");
    }

    // ── C3 / W-1 / S5: applyParams reads and start-up guard ──────────────────

    /**
     * CDK key set: campaigns.table, MODEL_MANIFEST_TABLE, decoder.table,
     * VEHICLE_CAMPAIGN_STATUS_TABLE — no DECODER_MANIFEST_TABLE or FWE_BASELINE.
     * applyParams must not throw; decoderManifestTable falls back to decoder.table;
     * baselineManifestName defaults to "cms-fleet-v3".
     *
     * <p>Mutant n3_c3_nofallback: applyParams reads only DECODER_MANIFEST_TABLE →
     * decoderManifestTable = "" → guard fires on the CDK config → THROWS, assertion fails.
     *
     * <p>Mutant n3_guard_always: guard condition is always true when model table is set →
     * THROWS even with the CDK key set → assertion fails.
     */
    @Test
    public void applyParams_cdkKeySet_noThrow_decoderTableEqualsDecoderTableParam() throws Exception {
        CampaignSyncProcessor.CampaignSyncSink sink = makeSink("cms-staging-campaigns");
        ParameterTool params = ParameterTool.fromMap(Map.of(
                "campaigns.table",               "cms-staging-campaigns",
                "MODEL_MANIFEST_TABLE",          "cms-staging-model-manifest",
                "decoder.table",                 "cms-staging-decoder-manifest",
                "VEHICLE_CAMPAIGN_STATUS_TABLE", "cms-staging-vehicle-campaign-status"
        ));
        CampaignSyncProcessor.CampaignSyncSink.applyParams(sink, params);
        assertEquals("decoder.table fallback must set decoderManifestTable",
                "cms-staging-decoder-manifest", getField(sink, "decoderManifestTable"));
        assertEquals("baseline must default to cms-fleet-v3 when param absent",
                "cms-fleet-v3", getField(sink, "baselineManifestName"));
        // Review g4 cycle 3 W-1: every read is pinned. Mutant c3_vcs_key (status-table read dropped) → caught.
        assertEquals("VEHICLE_CAMPAIGN_STATUS_TABLE must be read",
                "cms-staging-vehicle-campaign-status", getField(sink, "vehicleCampaignStatusTable"));
        assertEquals("MODEL_MANIFEST_TABLE must be read",
                "cms-staging-model-manifest", getField(sink, "modelManifestTable"));
    }

    /**
     * Review g4 cycle 3 S-1: main() builds its sink only through newSink, so the deployed job's config path is the
     * tested one. Mutant caught: newSink skips applyParams.
     */
    @Test
    public void newSink_cdkKeySet_appliesEveryRead() throws Exception {
        ParameterTool params = ParameterTool.fromMap(Map.of(
                "campaigns.table",               "cms-staging-campaigns",
                "fwe.config.bucket",             "cms-staging-flink-bucket",
                "aws.region",                    "us-west-2",
                "MODEL_MANIFEST_TABLE",          "cms-staging-model-manifest",
                "decoder.table",                 "cms-staging-decoder-manifest",
                "VEHICLE_CAMPAIGN_STATUS_TABLE", "cms-staging-vehicle-campaign-status"
        ));
        CampaignSyncProcessor.CampaignSyncSink sink =
                CampaignSyncProcessor.CampaignSyncSink.newSink(params, AgentFeatures.ALL_OFF);
        assertEquals("cms-staging-campaigns", getField(sink, "campaignsTable"));
        assertEquals("cms-staging-model-manifest", getField(sink, "modelManifestTable"));
        assertEquals("cms-staging-decoder-manifest", getField(sink, "decoderManifestTable"));
        assertEquals("cms-staging-vehicle-campaign-status", getField(sink, "vehicleCampaignStatusTable"));
        assertEquals("cms-fleet-v3", getField(sink, "baselineManifestName"));
    }

    /**
     * Review g4 cycle 3 S-2 (ported from the removed ensureClients test): model table and decoder key set but no
     * campaigns table → the start-up check throws. Mutant caught: the campaigns-table half of the check dropped.
     */
    @Test
    public void applyParams_modelTableSet_emptyCampaignsTable_throws() {
        CampaignSyncProcessor.CampaignSyncSink sink = makeSink("");
        ParameterTool params = ParameterTool.fromMap(Map.of(
                "MODEL_MANIFEST_TABLE", "cms-staging-model-manifest",
                "decoder.table",        "cms-staging-decoder-manifest"
        ));
        try {
            CampaignSyncProcessor.CampaignSyncSink.applyParams(sink, params);
            fail("expected IllegalStateException when the campaigns table is empty");
        } catch (IllegalStateException e) {
            assertTrue(e.getMessage().contains("campaigns table"));
        }
    }

    /**
     * FWE_BASELINE_DECODER_MANIFEST overrides the hardcoded default.
     *
     * <p>Mutant n3_s5_noparam: FWE_BASELINE_DECODER_MANIFEST ignored →
     * baselineManifestName = "cms-fleet-v3" ≠ "meridian-x-v1" → assertion fails.
     */
    @Test
    public void applyParams_customBaseline_setsBaselineName() throws Exception {
        CampaignSyncProcessor.CampaignSyncSink sink = makeSink("cms-staging-campaigns");
        ParameterTool params = ParameterTool.fromMap(Map.of(
                "FWE_BASELINE_DECODER_MANIFEST", "meridian-x-v1"
        ));
        CampaignSyncProcessor.CampaignSyncSink.applyParams(sink, params);
        assertEquals("FWE_BASELINE_DECODER_MANIFEST must set baselineManifestName",
                "meridian-x-v1", getField(sink, "baselineManifestName"));
    }

    /**
     * MODEL_MANIFEST_TABLE set but no decoder key: applyParams must throw at start-up.
     */
    @Test
    public void applyParams_modelTableSetNoDecoderKey_throws() {
        CampaignSyncProcessor.CampaignSyncSink sink = makeSink("cms-staging-campaigns");
        ParameterTool params = ParameterTool.fromMap(Map.of(
                "MODEL_MANIFEST_TABLE", "cms-staging-model-manifest"
                // neither DECODER_MANIFEST_TABLE nor decoder.table is present
        ));
        try {
            CampaignSyncProcessor.CampaignSyncSink.applyParams(sink, params);
            fail("expected IllegalStateException when MODEL_MANIFEST_TABLE is set but no decoder key");
        } catch (IllegalStateException e) {
            assertTrue("message must reference decoder",
                    e.getMessage().contains("DECODER_MANIFEST_TABLE") ||
                    e.getMessage().toLowerCase().contains("decoder"));
        }
    }

    /**
     * No MODEL_MANIFEST_TABLE, no decoder key: applyParams must not throw (stage-1 path).
     */
    @Test
    public void applyParams_noModelTable_noDecoderKey_noThrow() {
        CampaignSyncProcessor.CampaignSyncSink sink = makeSink("cms-staging-campaigns");
        ParameterTool params = ParameterTool.fromMap(Collections.emptyMap());
        // must not throw even without decoder key when MODEL_MANIFEST_TABLE is absent
        CampaignSyncProcessor.CampaignSyncSink.applyParams(sink, params);
    }

    /**
     * ensureClients() no longer has the start-up guard (moved to applyParams);
     * it still returns early when ddb is already injected.
     */
    @Test
    public void ensureClients_noGuardFire_whenModelTableEmpty() throws Exception {
        CampaignSyncProcessor.CampaignSyncSink sink = makeSink("some-campaigns");
        // modelManifestTable = "" (default) → guard block is skipped entirely
        // Pre-inject ddb so ensureClients() returns early after the guard
        setField(sink, "ddb", new NoopDdb());
        // Should not throw
        invokeEnsureClients(sink);
    }

    // ── S5: baseline from params ───────────────────────────────────────────────

    /**
     * S5: FWE_BASELINE_DECODER_MANIFEST param overrides the hardcoded default.
     */
    @Test
    public void baselineManifestName_readFromParam() {
        ParameterTool params = ParameterTool.fromMap(Map.of(
                "FWE_BASELINE_DECODER_MANIFEST", "cms-azimuth-v2"));
        String val = params.get("FWE_BASELINE_DECODER_MANIFEST",
                CampaignSyncProcessor.CampaignSyncSink.BASELINE_MANIFEST_NAME);
        assertEquals("FWE_BASELINE_DECODER_MANIFEST param must override default",
                "cms-azimuth-v2", val);
    }

    /**
     * S5: when FWE_BASELINE_DECODER_MANIFEST is absent, the default is "cms-fleet-v3".
     */
    @Test
    public void baselineManifestName_defaultsToCmsFleetV3() {
        ParameterTool params = ParameterTool.fromMap(Collections.emptyMap());
        String val = params.get("FWE_BASELINE_DECODER_MANIFEST",
                CampaignSyncProcessor.CampaignSyncSink.BASELINE_MANIFEST_NAME);
        assertEquals("default baseline must be cms-fleet-v3", "cms-fleet-v3", val);
    }

    /**
     * S5: baselineManifestName instance field initialises to the static default
     * and is overridable, verifying the field exists on the sink.
     */
    @Test
    public void baselineManifestName_instanceField_initializedToDefault() throws Exception {
        CampaignSyncProcessor.CampaignSyncSink sink = makeSink("campaigns");
        String val = getField(sink, "baselineManifestName");
        assertEquals("instance field must start at cms-fleet-v3",
                "cms-fleet-v3", val);
        // simulate what main() does when the param is set
        setField(sink, "baselineManifestName", "cms-azimuth-v2");
        val = getField(sink, "baselineManifestName");
        assertEquals("instance field must accept override", "cms-azimuth-v2", val);
    }

    // ── W3: buildStatusSink factory ────────────────────────────────────────────

    /**
     * W3: when perCarSink is null, buildStatusSink returns campaignRowSink directly.
     */
    @Test
    public void buildStatusSink_perCarSinkNull_returnsCampaignRowSinkDirectly() {
        RecordingSink campaignRow = new RecordingSink();
        SyncStatusSink result = CampaignSyncProcessor.CampaignSyncSink.buildStatusSink(campaignRow, null);
        assertSame("null perCarSink must return campaignRowSink unchanged", campaignRow, result);
    }

    /**
     * W3: per-vehicle row (7-arg writeCarStatus with ctx) → both sinks are called.
     *
     * <p>Mutant (reviewer's mut3): composite drops the perCarSink call →
     * perCarSink.writes == 0, assertion fails.
     */
    @Test
    public void buildStatusSink_perVehicle7arg_callsBothSinks() {
        RecordingSink campaignRow = new RecordingSink();
        RecordingSink perCar = new RecordingSink();
        SyncStatusSink composite = CampaignSyncProcessor.CampaignSyncSink.buildStatusSink(campaignRow, perCar);

        Map<String, AttributeValue> row = rowWithId("c-1");
        CarManifestContext ctx = new CarManifestContext("MODEL", "manifest@abc", null);
        composite.writeCarStatus(row, "VIN-1",
                new CheckinReconciler.CarState(CheckinReconciler.Status.HEALTHY, "s@1", 0L, null),
                1000L, Collections.emptyList(), Collections.emptyList(), ctx);

        assertEquals("campaignRowSink must receive 7-arg write", 1, campaignRow.writes7);
        // W3 mut3: drop perCar call → this assertion fails
        assertEquals("perCarSink must receive 7-arg write", 1, perCar.writes7);
        assertEquals("neither sink should receive 6-arg write", 0, campaignRow.writes6 + perCar.writes6);
    }

    /**
     * W3: all-row (6-arg writeCarStatus, no ctx) → both sinks are called.
     */
    @Test
    public void buildStatusSink_allRow6arg_callsBothSinks() {
        RecordingSink campaignRow = new RecordingSink();
        RecordingSink perCar = new RecordingSink();
        SyncStatusSink composite = CampaignSyncProcessor.CampaignSyncSink.buildStatusSink(campaignRow, perCar);

        composite.writeCarStatus(rowWithId("c-2"), "VIN-2",
                new CheckinReconciler.CarState(CheckinReconciler.Status.PENDING, null, 0L, "reason"),
                2000L, Collections.emptyList(), Collections.emptyList());

        assertEquals("campaignRowSink must receive 6-arg write", 1, campaignRow.writes6);
        assertEquals("perCarSink must receive 6-arg write", 1, perCar.writes6);
        assertEquals("neither sink should receive 7-arg write", 0, campaignRow.writes7 + perCar.writes7);
    }

    /**
     * Review g4 cycle 2 S-2: a failed status-table write is not "written". For an `all` row the campaign-row sink only
     * stamps lastCheckinAt, so returning r1 || r2 cached the state while the status item stayed stale.
     * Mutant caught: composite returns r1 || r2.
     */
    @Test
    public void buildStatusSink_perCarWriteFails_compositeReturnsFalse_bothArities() {
        RecordingSink campaignRow = new RecordingSink();
        RecordingSink perCar = new RecordingSink();
        perCar.carStatusResult = false;
        SyncStatusSink composite = CampaignSyncProcessor.CampaignSyncSink.buildStatusSink(campaignRow, perCar);
        Map<String, AttributeValue> row = rowWithId("c-all");
        row.put("targetArn", AttributeValue.fromS("all"));
        CheckinReconciler.CarState st =
                new CheckinReconciler.CarState(CheckinReconciler.Status.PENDING, null, 0L, null);

        assertFalse("6-arg: failed per-car write must return false",
                composite.writeCarStatus(row, "VIN-S2", st, 1L, Collections.emptyList(), Collections.emptyList()));
        assertFalse("7-arg: failed per-car write must return false",
                composite.writeCarStatus(row, "VIN-S2", st, 1L, Collections.emptyList(), Collections.emptyList(),
                        new CarManifestContext("M", "m@1", null)));
        // Review g4 cycle 3 S-3: the campaign-row side failing also returns false. Mutant caught: `return r2`.
        perCar.carStatusResult = true;
        campaignRow.carStatusResult = false;
        assertFalse("6-arg: failed campaign-row write must return false",
                composite.writeCarStatus(row, "VIN-S2", st, 1L, Collections.emptyList(), Collections.emptyList()));
        assertFalse("7-arg: failed campaign-row write must return false",
                composite.writeCarStatus(row, "VIN-S2", st, 1L, Collections.emptyList(), Collections.emptyList(),
                        new CarManifestContext("M", "m@1", null)));
        campaignRow.carStatusResult = true;
        assertTrue("both succeed → true",
                composite.writeCarStatus(row, "VIN-S2", st, 1L, Collections.emptyList(), Collections.emptyList()));
    }

    /**
     * W3: writeRowSyncId (3-arg) → campaignRowSink only; perCarSink is not called.
     */
    @Test
    public void buildStatusSink_writeRowSyncId3arg_campaignRowSinkOnly() {
        RecordingSink campaignRow = new RecordingSink();
        RecordingSink perCar = new RecordingSink();
        SyncStatusSink composite = CampaignSyncProcessor.CampaignSyncSink.buildStatusSink(campaignRow, perCar);

        composite.writeRowSyncId(rowWithId("c-3"), "sync-id@abc", 3000L);

        assertEquals("campaignRowSink must receive 3-arg writeRowSyncId", 1, campaignRow.writeRowSyncId3);
        assertEquals("perCarSink must NOT receive 3-arg writeRowSyncId", 0, perCar.writeRowSyncId3);
    }

    /**
     * W3: writeRowSyncId (4-arg) → campaignRowSink only; perCarSink is not called.
     */
    @Test
    public void buildStatusSink_writeRowSyncId4arg_campaignRowSinkOnly() {
        RecordingSink campaignRow = new RecordingSink();
        RecordingSink perCar = new RecordingSink();
        SyncStatusSink composite = CampaignSyncProcessor.CampaignSyncSink.buildStatusSink(campaignRow, perCar);

        composite.writeRowSyncId(rowWithId("c-4"), "cms-fleet-v3", "sync-id@def", 4000L);

        assertEquals("campaignRowSink must receive 4-arg writeRowSyncId", 1, campaignRow.writeRowSyncId4);
        assertEquals("perCarSink must NOT receive 4-arg writeRowSyncId", 0, perCar.writeRowSyncId4);
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    private static Map<String, AttributeValue> rowWithId(String campaignId) {
        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("campaignId", AttributeValue.fromS(campaignId));
        row.put("targetArn", AttributeValue.fromS("vehicle:TEST-VIN"));
        return row;
    }

    // ── Recording sink ────────────────────────────────────────────────────────

    static class RecordingSink implements SyncStatusSink {
        int writes6 = 0;
        int writes7 = 0;
        int writeRowSyncId3 = 0;
        int writeRowSyncId4 = 0;
        boolean carStatusResult = true; // what writeCarStatus returns (S-2: a failing sink)

        @Override
        public boolean writeCarStatus(Map<String, AttributeValue> row, String vin,
                CheckinReconciler.CarState state, long lastCheckinAt,
                List<Integer> undecodable, List<Integer> duplicates) {
            writes6++;
            return carStatusResult;
        }

        @Override
        public boolean writeCarStatus(Map<String, AttributeValue> row, String vin,
                CheckinReconciler.CarState state, long lastCheckinAt,
                List<Integer> undecodable, List<Integer> duplicates,
                CarManifestContext ctx) {
            writes7++;
            return carStatusResult;
        }

        @Override
        public boolean writeRowSyncId(Map<String, AttributeValue> row, String newSyncId, long now) {
            writeRowSyncId3++;
            return true;
        }

        @Override
        public boolean writeRowSyncId(Map<String, AttributeValue> row, String manifestBase,
                String newSyncId, long now) {
            writeRowSyncId4++;
            return true;
        }
    }

    // ── No-op DDB (for guard bypass) ──────────────────────────────────────────

    static class NoopDdb implements DynamoDbClient {
        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    // ── FG17.1 MUST 1: newSink passes LKS properties to the full constructor ──

    /**
     * FG17.1 MUST 1 (a): newSink with lks.sync.enabled=true and the two table params yields a
     * sink whose lksEnabled=true, lksTemplatesTable, and lksVehicleStateTable match the params.
     *
     * <p>Mutant fg17_1_drop_lks_enabled: newSink drops the lks.sync.enabled read (passes false
     * unconditionally) → lksEnabled=false → assertTrue fails.
     */
    @Test
    public void newSink_lksProperties_setOnSink() throws Exception {
        ParameterTool params = ParameterTool.fromMap(Map.of(
                "campaigns.table",         "cms-staging-campaigns",
                "lks.sync.enabled",        "true",
                "lks.templates.table",     "cms-staging-lks-templates",
                "lks.vehicle.state.table", "cms-staging-lks-vehicle-state"
        ));
        CampaignSyncProcessor.CampaignSyncSink sink =
                CampaignSyncProcessor.CampaignSyncSink.newSink(params, AgentFeatures.ALL_OFF);
        assertTrue("lksEnabled must be true when lks.sync.enabled=true",
                (Boolean) getField(sink, "lksEnabled"));
        assertEquals("lksTemplatesTable must equal lks.templates.table",
                "cms-staging-lks-templates", getField(sink, "lksTemplatesTable"));
        assertEquals("lksVehicleStateTable must equal lks.vehicle.state.table",
                "cms-staging-lks-vehicle-state", getField(sink, "lksVehicleStateTable"));
    }

    /**
     * FG17.1 MUST 1 (b): absent lks.sync.enabled → lksEnabled=false (safe default).
     */
    @Test
    public void newSink_lksAbsent_lksDisabled() throws Exception {
        ParameterTool params = ParameterTool.fromMap(Map.of(
                "campaigns.table", "cms-staging-campaigns"
        ));
        CampaignSyncProcessor.CampaignSyncSink sink =
                CampaignSyncProcessor.CampaignSyncSink.newSink(params, AgentFeatures.ALL_OFF);
        assertFalse("lksEnabled must be false when lks.sync.enabled is absent",
                (Boolean) getField(sink, "lksEnabled"));
    }
}
