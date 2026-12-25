// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.*;
import com.amazonaws.iot.autobahn.schemas.CommonTypes.*;
import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.BeforeClass;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.io.InputStream;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.*;

import static org.junit.Assert.*;

/**
 * T5.1a — Tests for {@code CampaignSyncProcessor.buildSchemeForPlan} options:
 *
 * <ul>
 *   <li>D4 per-signal options: sample_buffer_size, minimum_sample_period_ms, data_partition_id
 *   <li>D4 window function period: fixed_window_period_ms (collected + condition-only)
 *   <li>D4 scheme-level options: after_duration_ms, persist_all_collected_data,
 *       compress_collected_data, priority
 *   <li>D11 store-and-forward: PartitionConfiguration, campaign_arn (S&amp;F only)
 *   <li>D11 upload condition-only signals added after collected, in ascending ID order
 *   <li>Golden no-churn: 16 stage-1 rows keep their SyncIds.schemeSyncId values
 * </ul>
 *
 * <p>MUTANT tests (each assertion is specifically placed to catch the named mutant):
 * <ul>
 *   <li>MUTANT-ARN  — campaign_arn set on every scheme (non-S&amp;F gets ARN)
 *   <li>MUTANT-IDX  — data_partition_id index off by one
 *   <li>MUTANT-BOOL — spoolingMode "OFF" / false option mapped to persist=true
 *   <li>MUTANT-ORD  — condition-only entries inserted before collected ones
 *   <li>MUTANT-WIN  — window period not set on fixed_window_period_ms
 * </ul>
 */
public class CampaignSyncProcessorOptionsTest {

    // ── Manifest constants ────────────────────────────────────────────────────

    private static final String SYNC_ID   = "meridian-azimuth-v1@d709385d19c5";
    private static final String BASE_NAME = "meridian-azimuth-v1";
    /** Signal IDs present in the manifest (matches CampaignSyncProcessorBuildTest). */
    private static final Set<Integer> MANIFEST_SIGS = new HashSet<>(
            Arrays.asList(1, 2, 3, 4, 5, 40, 44, 100, 200, 901));

    private static final ObjectMapper MAPPER = new ObjectMapper();

    // ── Shared infrastructure ─────────────────────────────────────────────────

    /**
     * Builds a {@link CampaignSyncProcessor.ManifestInfo} with the given signal IDs.
     */
    private static CampaignSyncProcessor.ManifestInfo makeManifest(Set<Integer> sigIds) {
        DecoderManifest.Builder dm = DecoderManifest.newBuilder().setSyncId(SYNC_ID);
        for (int id : sigIds) {
            dm.addCanSignals(CANSignal.newBuilder().setSignalId(id).build());
        }
        byte[] bytes = dm.build().toByteArray();
        return new CampaignSyncProcessor.ManifestInfo(bytes, SYNC_ID, BASE_NAME,
                Collections.unmodifiableSet(new HashSet<>(sigIds)));
    }

    private static CampaignSyncProcessor.ManifestInfo defaultManifest() {
        return makeManifest(MANIFEST_SIGS);
    }

    private static CampaignSyncProcessor.CampaignSyncSink buildSink() throws Exception {
        CampaignSyncProcessor.CampaignSyncSink sink =
                new CampaignSyncProcessor.CampaignSyncSink(
                        "test-campaigns", "test-bucket", "us-east-2", "", "");
        setField(sink, "ddb",              new NoopDdb());
        setField(sink, "manifestDelivered", new HashSet<>());
        setField(sink, "vinToVehicleId",    new HashMap<>());
        setField(sink, "lastCheckin",       new HashMap<>());
        setField(sink, "syncedVehicles",    new HashSet<>());
        setField(sink, "allCampaignsCache", new ArrayList<>());
        setField(sink, "campaignsCacheTime", 0L);
        setField(sink, "lastStaleCheck",     System.currentTimeMillis());
        return sink;
    }

    private static void setField(Object target, String name, Object value) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField(name);
        f.setAccessible(true);
        f.set(target, value);
    }

    /** Calls the private {@code buildSchemeForPlan} via reflection. */
    private static CollectionScheme buildScheme(
            CampaignSyncProcessor.CampaignSyncSink sink,
            Map<String, AttributeValue> row,
            CampaignSchemeValidator.ValidationResult vr,
            CampaignSyncProcessor.ManifestInfo m) throws Exception {
        Method method = CampaignSyncProcessor.CampaignSyncSink.class
                .getDeclaredMethod("buildSchemeForPlan",
                        Map.class,
                        CampaignSchemeValidator.ValidationResult.class,
                        CampaignSyncProcessor.ManifestInfo.class);
        method.setAccessible(true);
        return (CollectionScheme) method.invoke(sink, row, vr, m);
    }

    // ── Row builders ──────────────────────────────────────────────────────────

    private static Map<String, AttributeValue> baseMeta(String campaignName) {
        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("campaignId",        AttributeValue.fromS("c-test"));
        row.put("campaignName",      AttributeValue.fromS(campaignName));
        row.put("status",            AttributeValue.fromS("RUNNING"));
        row.put("targetArn",         AttributeValue.fromS("vehicle:TEST"));
        row.put("decoderManifestId", AttributeValue.fromS(BASE_NAME));
        return row;
    }

    private static Map<String, AttributeValue> timeBasedRow(
            String campaignName,
            Map<String, AttributeValue> extraCsFields,
            List<Integer> signals) {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type",     AttributeValue.fromS("TIME_BASED"));
        cs.put("periodMs", AttributeValue.fromN("30000"));
        cs.putAll(extraCsFields);

        Map<String, AttributeValue> row = baseMeta(campaignName);
        row.put("collectionScheme", AttributeValue.fromM(cs));
        List<AttributeValue> sigs = new ArrayList<>();
        for (int s : signals) sigs.add(AttributeValue.fromN(String.valueOf(s)));
        row.put("signalsToCollect", AttributeValue.fromL(sigs));
        return row;
    }

    private static Map<String, AttributeValue> condBasedRow(
            String campaignName, String expression,
            Map<String, AttributeValue> extraCsFields,
            List<Integer> signals) {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type",                AttributeValue.fromS("CONDITION_BASED"));
        cs.put("conditionExpression", AttributeValue.fromS(expression));
        cs.putAll(extraCsFields);

        Map<String, AttributeValue> row = baseMeta(campaignName);
        row.put("collectionScheme", AttributeValue.fromM(cs));
        List<AttributeValue> sigs = new ArrayList<>();
        for (int s : signals) sigs.add(AttributeValue.fromN(String.valueOf(s)));
        row.put("signalsToCollect", AttributeValue.fromL(sigs));
        return row;
    }

    // ── Helper: signalOptions attribute map ───────────────────────────────────

    /**
     * Builds a {@code signalOptions} {@link AttributeValue} map.
     * Each entry: signalId → {maxSampleCount?, minimumSamplingIntervalMs?, dataPartitionId?}
     */
    private static AttributeValue sigOpts(Object... kv) {
        // kv: (sigId, optMap), (sigId, optMap), ...
        Map<String, AttributeValue> outer = new LinkedHashMap<>();
        for (int i = 0; i < kv.length; i += 2) {
            String key = String.valueOf(kv[i]);
            @SuppressWarnings("unchecked")
            Map<String, Object> opts = (Map<String, Object>) kv[i + 1];
            Map<String, AttributeValue> inner = new LinkedHashMap<>();
            opts.forEach((k, v) -> {
                if (v instanceof Integer || v instanceof Long) {
                    inner.put(k, AttributeValue.fromN(String.valueOf(v)));
                } else {
                    inner.put(k, AttributeValue.fromS(String.valueOf(v)));
                }
            });
            outer.put(key, AttributeValue.fromM(inner));
        }
        return AttributeValue.fromM(outer);
    }

    // ── Helper: partition attribute builder ───────────────────────────────────

    private static AttributeValue buildPartition(
            String id, String location, long maxMb, long ttlDays, String uploadExpr) {
        Map<String, AttributeValue> maxSize = new LinkedHashMap<>();
        maxSize.put("unit",  AttributeValue.fromS("MB"));
        maxSize.put("value", AttributeValue.fromN(String.valueOf(maxMb)));

        Map<String, AttributeValue> ttl = new LinkedHashMap<>();
        ttl.put("unit",  AttributeValue.fromS("DAYS"));
        ttl.put("value", AttributeValue.fromN(String.valueOf(ttlDays)));

        Map<String, AttributeValue> storOpts = new LinkedHashMap<>();
        storOpts.put("storageLocation",   AttributeValue.fromS(location));
        storOpts.put("maximumSize",       AttributeValue.fromM(maxSize));
        storOpts.put("minimumTimeToLive", AttributeValue.fromM(ttl));

        Map<String, AttributeValue> uploadOpts = new LinkedHashMap<>();
        uploadOpts.put("expression", AttributeValue.fromS(uploadExpr));

        Map<String, AttributeValue> part = new LinkedHashMap<>();
        part.put("id",             AttributeValue.fromS(id));
        part.put("storageOptions", AttributeValue.fromM(storOpts));
        part.put("uploadOptions",  AttributeValue.fromM(uploadOpts));
        return AttributeValue.fromM(part);
    }

    // ── Validation helper ─────────────────────────────────────────────────────

    private static CampaignSchemeValidator.ValidationResult validateWith(
            Map<String, AttributeValue> row, AgentFeatures features) {
        return CampaignSchemeValidator.validate(row, MANIFEST_SIGS,
                Collections.emptySet(), features);
    }

    // ── D4 per-signal options ─────────────────────────────────────────────────

    /**
     * sample_buffer_size, minimum_sample_period_ms are taken from signalOptions.
     * Signals without entries keep defaults (buffer=1, period=0).
     */
    @Test
    public void signalOptions_applied_to_signal_information() throws Exception {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("signalOptions", sigOpts(
                1, Map.of("maxSampleCount", 1, "minimumSamplingIntervalMs", 100),
                2, Map.of("minimumSamplingIntervalMs", 200)));
        Map<String, AttributeValue> row = timeBasedRow("opts-test", cs, Arrays.asList(1, 2, 3));

        CampaignSchemeValidator.ValidationResult vr = validateWith(row, AgentFeatures.ALL_OFF);
        assertTrue("row must be valid: " + vr.errorCodes, vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());
        assertEquals(3, scheme.getSignalInformationCount());

        SignalInformation si1 = sigInfoById(scheme, 1);
        assertNotNull("signal 1 must be in scheme", si1);
        assertEquals("MUTANT-WIN/sample_buffer_size for sig 1", 1, si1.getSampleBufferSize());
        assertEquals("MUTANT-WIN/minimum_sample_period_ms for sig 1", 100, si1.getMinimumSamplePeriodMs());

        SignalInformation si2 = sigInfoById(scheme, 2);
        assertNotNull(si2);
        assertEquals("minimum_sample_period_ms for sig 2", 200, si2.getMinimumSamplePeriodMs());
        // buffer default
        assertEquals("buffer default for sig 2", 1, si2.getSampleBufferSize());

        SignalInformation si3 = sigInfoById(scheme, 3);
        assertNotNull(si3);
        assertEquals("buffer default for sig 3", 1, si3.getSampleBufferSize());
        assertEquals("period default for sig 3", 0, si3.getMinimumSamplePeriodMs());
    }

    /**
     * 2b T8.3: an accepted buffer above 1 (here 10, spec § F item 2) reaches the car as the
     * signal's sample_buffer_size. Mutant: validator leaves maxSampleCount at 1 for msc > 1
     * (the pre-2b assignment) → built size 1 → this test fails.
     */
    @Test
    public void signalOptions_buffer_above_one_reaches_scheme() throws Exception {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("signalOptions", sigOpts(
                1, Map.of("maxSampleCount", 10, "minimumSamplingIntervalMs", 100),
                2, Map.of("minimumSamplingIntervalMs", 200)));
        Map<String, AttributeValue> row = timeBasedRow("buf-test", cs, Arrays.asList(1, 2));

        CampaignSchemeValidator.ValidationResult vr = validateWith(row, AgentFeatures.ALL_OFF);
        assertTrue("row must be valid: " + vr.errorCodes, vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());
        assertEquals("buffer for sig 1", 10, sigInfoById(scheme, 1).getSampleBufferSize());
        assertEquals("buffer default for sig 2", 1, sigInfoById(scheme, 2).getSampleBufferSize());
    }

    /**
     * MUTANT-WIN: fixed_window_period_ms of a collected signal is set to the
     * window function's period from the condition expression.
     * If the period were NOT set, fixed_window_period_ms would be 0 and this test fails.
     */
    @Test
    public void window_period_on_collected_signal() throws Exception {
        // Condition: last_window_avg(signal(1), 5000) > 10 — signal 1 is also collected
        Map<String, AttributeValue> row = condBasedRow("win-test",
                "last_window_avg(signal(1), 5000) > 10.0",
                Collections.emptyMap(), Arrays.asList(1));

        CampaignSchemeValidator.ValidationResult vr = validateWith(row, AgentFeatures.ALL_OFF);
        assertTrue("row must be valid: " + vr.errorCodes, vr.isOk());
        // Parser must have recorded the window period
        assertFalse("windowPeriods must be non-empty", vr.conditionAst.windowPeriods().isEmpty());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());
        SignalInformation si1 = sigInfoById(scheme, 1);
        assertNotNull(si1);
        // MUTANT-WIN: if fixed_window_period_ms were left at 0, this assertion fails.
        assertEquals("fixed_window_period_ms must equal the window period", 5000, si1.getFixedWindowPeriodMs());
    }

    /**
     * MUTANT-WIN: fixed_window_period_ms of a condition-only signal (not collected) is
     * set to the window period.
     */
    @Test
    public void window_period_on_condition_only_signal() throws Exception {
        // Condition: prev_last_window_min(signal(44), 3000) < 5 — signal 44 NOT in signalsToCollect
        Map<String, AttributeValue> row = condBasedRow("win-condonly-test",
                "prev_last_window_min(signal(44), 3000) < 5.0",
                Collections.emptyMap(), Arrays.asList(1));

        CampaignSchemeValidator.ValidationResult vr = validateWith(row, AgentFeatures.ALL_OFF);
        assertTrue("row must be valid: " + vr.errorCodes, vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());
        // signal 44 must be condition-only
        SignalInformation si44 = sigInfoById(scheme, 44);
        assertNotNull("signal 44 must be in signal_information", si44);
        assertTrue("signal 44 must be condition_only", si44.getConditionOnlySignal());
        // MUTANT-WIN: if fixed_window_period_ms were left at 0, this assertion fails.
        assertEquals("fixed_window_period_ms must equal the window period", 3000, si44.getFixedWindowPeriodMs());
    }

    // ── D4 scheme-level options ───────────────────────────────────────────────

    @Test
    public void scheme_options_spooling_to_disk_sets_persist() throws Exception {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("spoolingMode", AttributeValue.fromS("TO_DISK"));
        Map<String, AttributeValue> row = timeBasedRow("spool-test", cs, Arrays.asList(1));

        CampaignSchemeValidator.ValidationResult vr = validateWith(row, AgentFeatures.ALL_OFF);
        assertTrue(vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());
        assertTrue("persist_all_collected_data must be true for TO_DISK", scheme.getPersistAllCollectedData());
    }

    /**
     * MUTANT-BOOL: spoolingMode "OFF" (or absent) must NOT set persist=true.
     * If the builder incorrectly mapped OFF → true this test would fail.
     */
    @Test
    public void scheme_options_spooling_off_persist_false() throws Exception {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("spoolingMode", AttributeValue.fromS("OFF"));
        Map<String, AttributeValue> row = timeBasedRow("spool-off-test", cs, Arrays.asList(1));

        CampaignSchemeValidator.ValidationResult vr = validateWith(row, AgentFeatures.ALL_OFF);
        assertTrue(vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());
        // MUTANT-BOOL: if OFF were mapped to true, this assertion fails.
        assertFalse("persist_all_collected_data must be false for spoolingMode=OFF", scheme.getPersistAllCollectedData());
    }

    @Test
    public void scheme_options_compression_snappy() throws Exception {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("compression", AttributeValue.fromS("SNAPPY"));
        Map<String, AttributeValue> row = timeBasedRow("comp-test", cs, Arrays.asList(1));

        CampaignSchemeValidator.ValidationResult vr = validateWith(row, AgentFeatures.ALL_OFF);
        assertTrue(vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());
        assertTrue("compress_collected_data must be true for SNAPPY", scheme.getCompressCollectedData());
    }

    /**
     * MUTANT-BOOL: compression "OFF" must NOT set compress=true.
     */
    @Test
    public void scheme_options_compression_off_is_false() throws Exception {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("compression", AttributeValue.fromS("OFF"));
        Map<String, AttributeValue> row = timeBasedRow("comp-off-test", cs, Arrays.asList(1));

        CampaignSchemeValidator.ValidationResult vr = validateWith(row, AgentFeatures.ALL_OFF);
        assertTrue(vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());
        // MUTANT-BOOL: if OFF were mapped to true, this assertion fails.
        assertFalse("compress_collected_data must be false for compression=OFF", scheme.getCompressCollectedData());
    }

    @Test
    public void scheme_options_post_trigger_duration() throws Exception {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("postTriggerCollectionDuration", AttributeValue.fromN("5000"));
        Map<String, AttributeValue> row = condBasedRow("ptcd-test",
                "signal(40) > 0.3", cs, Arrays.asList(40));

        CampaignSchemeValidator.ValidationResult vr = validateWith(row, AgentFeatures.ALL_OFF);
        assertTrue(vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());
        assertEquals("after_duration_ms must equal postTriggerCollectionDuration", 5000, scheme.getAfterDurationMs());
    }

    @Test
    public void scheme_options_priority() throws Exception {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("priority", AttributeValue.fromN("7"));
        Map<String, AttributeValue> row = timeBasedRow("pri-test", cs, Arrays.asList(1));

        CampaignSchemeValidator.ValidationResult vr = validateWith(row, AgentFeatures.ALL_OFF);
        assertTrue(vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());
        assertEquals("priority must be set", 7, scheme.getPriority());
    }

    // ── D4 data_partition_id ──────────────────────────────────────────────────

    /**
     * MUTANT-IDX: signal's data_partition_id must equal the ZERO-BASED INDEX of the
     * partition, not the value sent by the caller.
     * If the index were off by one (1-based), this assertion catches it.
     */
    @Test
    public void data_partition_id_is_index_not_offset() throws Exception {
        // Two partitions: "default" (index 0) and "critical" (index 1)
        List<AttributeValue> partList = Arrays.asList(
                buildPartition("default",  "default_data",  10, 7, "signal(40) < 1"),
                buildPartition("critical", "critical_data", 20, 1, "signal(40) > 5")
        );
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("dataPartitions", AttributeValue.fromL(partList));
        // signal 1 assigned to "critical" (index 1)
        cs.put("signalOptions", sigOpts(1, Map.of("dataPartitionId", "critical")));
        Map<String, AttributeValue> row = condBasedRow("part-idx-test",
                "signal(40) > 0.3", cs, Arrays.asList(1, 40));

        AgentFeatures features = new AgentFeatures(false, false, true);
        CampaignSchemeValidator.ValidationResult vr = validateWith(row, features);
        assertTrue("row must be valid: " + vr.errorCodes, vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());

        SignalInformation si1 = sigInfoById(scheme, 1);
        assertNotNull(si1);
        // MUTANT-IDX: if the index were 0 (wrong) or 2 (1-based offset), this fails.
        assertEquals("data_partition_id must be 1 (critical is at index 1)", 1, si1.getDataPartitionId());

        // Signal 40: no signalOptions entry → index defaults to 0
        SignalInformation si40 = sigInfoById(scheme, 40);
        assertNotNull(si40);
        assertEquals("data_partition_id default is 0 (first partition)", 0, si40.getDataPartitionId());
    }

    // ── D11 store-and-forward ─────────────────────────────────────────────────

    /**
     * S&F scheme has PartitionConfigurations in list order with correct bytes/ttl/location
     * and upload condition trees.  MUTANT-ARN: campaign_arn must be "cms:campaign/<name>".
     */
    @Test
    public void store_and_forward_partition_config_and_campaign_arn() throws Exception {
        // 50 MB, 7 days → 52_428_800 bytes, 604_800 s
        List<AttributeValue> partList = Collections.singletonList(
                buildPartition("default", "default_data", 50, 7, "signal(40) < 1")
        );
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("dataPartitions", AttributeValue.fromL(partList));
        Map<String, AttributeValue> row = condBasedRow("my-campaign",
                "signal(40) > 0.3", cs, Arrays.asList(40));

        AgentFeatures features = new AgentFeatures(false, false, true);
        CampaignSchemeValidator.ValidationResult vr = validateWith(row, features);
        assertTrue("row must be valid: " + vr.errorCodes, vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());

        // ── store_and_forward_configuration present ──
        assertTrue("store_and_forward_configuration must be set", scheme.hasStoreAndForwardConfiguration());
        StoreAndForwardConfiguration saf = scheme.getStoreAndForwardConfiguration();
        assertEquals("one partition expected", 1, saf.getPartitionConfigurationCount());

        PartitionConfiguration pc = saf.getPartitionConfiguration(0);
        assertTrue("partition must have storage_options", pc.hasStorageOptions());
        StorageOptions so = pc.getStorageOptions();
        assertEquals("maximum_size_in_bytes: 50 MB = 52_428_800", 52_428_800L, so.getMaximumSizeInBytes());
        assertEquals("minimum_time_to_live_in_seconds: 7 days = 604_800", 604_800, so.getMinimumTimeToLiveInSeconds());
        assertEquals("storage_location", "default_data", so.getStorageLocation());

        assertTrue("partition must have upload_options", pc.hasUploadOptions());
        assertTrue("upload condition tree must be set", pc.getUploadOptions().hasConditionTree());

        // MUTANT-ARN: if campaign_arn were NOT set on S&F schemes, this fails.
        assertEquals("campaign_arn must be set on S&F scheme", "cms:campaign/my-campaign", scheme.getCampaignArn());
    }

    /**
     * MUTANT-ARN: a non-S&F scheme must NOT have campaign_arn set.
     * If campaign_arn were set on every scheme, this assertion fails.
     */
    @Test
    public void non_saf_scheme_has_no_campaign_arn() throws Exception {
        Map<String, AttributeValue> row = timeBasedRow("plain-campaign",
                Collections.emptyMap(), Arrays.asList(1, 2));

        CampaignSchemeValidator.ValidationResult vr = validateWith(row, AgentFeatures.ALL_OFF);
        assertTrue(vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());

        // MUTANT-ARN: if campaign_arn were always set, this would be "cms:campaign/plain-campaign" and fail.
        assertTrue("campaign_arn must be empty string for non-S&F scheme",
                scheme.getCampaignArn().isEmpty());
        assertFalse("store_and_forward_configuration must not be set for non-S&F scheme",
                scheme.hasStoreAndForwardConfiguration());
    }

    /**
     * S&F with two partitions: configs appear in list order.
     */
    @Test
    public void store_and_forward_two_partitions_in_order() throws Exception {
        // 10 MB, 1 day
        // 100 MB, 14 days
        List<AttributeValue> partList = Arrays.asList(
                buildPartition("fast",  "fast_data",  10,  1,  "signal(40) > 5"),
                buildPartition("slow",  "slow_data",  100, 14, "signal(40) < 1")
        );
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("dataPartitions", AttributeValue.fromL(partList));
        Map<String, AttributeValue> row = condBasedRow("two-part-campaign",
                "signal(40) > 0.3", cs, Arrays.asList(40));

        AgentFeatures features = new AgentFeatures(false, false, true);
        CampaignSchemeValidator.ValidationResult vr = validateWith(row, features);
        assertTrue("row must be valid: " + vr.errorCodes, vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());
        StoreAndForwardConfiguration saf = scheme.getStoreAndForwardConfiguration();
        assertEquals(2, saf.getPartitionConfigurationCount());
        // First partition: "fast"
        assertEquals("fast_data", saf.getPartitionConfiguration(0).getStorageOptions().getStorageLocation());
        // Second partition: "slow"
        assertEquals("slow_data", saf.getPartitionConfiguration(1).getStorageOptions().getStorageLocation());
    }

    /**
     * MUTANT-ORD: condition-only signals from upload conditions must appear AFTER all
     * collected signals in signal_information.
     * If they were inserted before, this test fails.
     */
    @Test
    public void upload_condition_only_signals_after_collected() throws Exception {
        // signal 100 is used in upload condition but not collected
        List<AttributeValue> partList = Collections.singletonList(
                buildPartition("default", "default_data", 50, 7, "signal(100) < 50")
        );
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("dataPartitions", AttributeValue.fromL(partList));
        // Collected signals: 1, 2 (must appear BEFORE condition-only 100)
        Map<String, AttributeValue> row = condBasedRow("ord-test",
                "signal(40) > 0.3", cs, Arrays.asList(1, 2));

        AgentFeatures features = new AgentFeatures(false, false, true);
        CampaignSchemeValidator.ValidationResult vr = validateWith(row, features);
        assertTrue("row must be valid: " + vr.errorCodes, vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());

        // Find indices in signal_information list
        int idx1   = indexOfSigId(scheme, 1);
        int idx2   = indexOfSigId(scheme, 2);
        int idx40  = indexOfSigId(scheme, 40);  // condition-only from collection condition
        int idx100 = indexOfSigId(scheme, 100); // condition-only from upload condition

        assertTrue("signal 1 must be present", idx1 >= 0);
        assertTrue("signal 2 must be present", idx2 >= 0);
        assertTrue("signal 40 must be present (cond-only)", idx40 >= 0);
        assertTrue("signal 100 must be present (upload cond-only)", idx100 >= 0);

        // Collected signals (1, 2) must appear before condition-only (40, 100)
        // MUTANT-ORD: if upload-condition-only signals were inserted first, idx100 < idx1 and this fails.
        assertTrue("collected signal 1 must precede upload-cond-only signal 100", idx1 < idx100);
        assertTrue("collected signal 2 must precede upload-cond-only signal 100", idx2 < idx100);

        // signal 100 must be condition_only
        assertTrue("signal 100 must be condition_only", scheme.getSignalInformation(idx100).getConditionOnlySignal());
    }

    /**
     * Upload condition-only signals appear in ascending ID order.
     */
    @Test
    public void upload_condition_only_signals_ascending_order() throws Exception {
        // Two upload conditions using signals 200 and 100 (100 < 200, but conditions list 200 first)
        List<AttributeValue> partList = Arrays.asList(
                buildPartition("p1", "p1_data", 10, 1, "signal(200) > 1"),
                buildPartition("p2", "p2_data", 10, 1, "signal(100) < 50")
        );
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("dataPartitions", AttributeValue.fromL(partList));
        Map<String, AttributeValue> row = condBasedRow("asc-test",
                "signal(40) > 0.3", cs, Arrays.asList(40));

        AgentFeatures features = new AgentFeatures(false, false, true);
        CampaignSchemeValidator.ValidationResult vr = validateWith(row, features);
        assertTrue("row must be valid: " + vr.errorCodes, vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());

        int idx100 = indexOfSigId(scheme, 100);
        int idx200 = indexOfSigId(scheme, 200);
        assertTrue("signal 100 and 200 must be present", idx100 >= 0 && idx200 >= 0);
        // Ascending: 100 before 200 regardless of partition order
        assertTrue("signal 100 (id=100) must precede signal 200 (id=200)", idx100 < idx200);
    }

    // ── Golden no-churn ───────────────────────────────────────────────────────

    /**
     * Every stage-1 vector row (ok, no "since":"2a") produces the SAME schemeSyncId
     * as the main-branch (72511d747) code.  Verifies that T5.1a additions don't
     * change the bytes of schemes for rows without new options.
     *
     * <p>Golden literals were recomputed with the code against manifest
     * meridian-azimuth-v1@d709385d19c5 (the stage-1 scheme bytes are those of main 72511d747).
     */
    @Test
    public void golden_stage1_rows_keep_sync_ids() throws Exception {
        // Literals printed by this test's mismatch output with SYNC_ID = meridian-azimuth-v1@d709385d19c5
        // MUTANT-ARN: if campaign_arn were always set, every hash would change and this test fails.
        // MUTANT-ORD: if condition-only signals were reordered, hashes for conditioned rows would change.
        final Map<String, String> GOLDEN = new LinkedHashMap<String, String>() {{
            // time-based ok
            put("time-based-ok", "time-based-ok@2d61e5336185");
            // time-based integral float period ok
            put("time-based-integral-float-period-ok", "time-based-integral-float-period-ok@52d3a9a08c33");
            // time-based lower bound
            put("time-based-lower-bound", "time-based-lower-bound@948a659098c4");
            // time-based upper bound
            put("time-based-upper-bound", "time-based-upper-bound@7dfa09747549");
            // condition-based ok with defaults
            put("condition-based-ok-with-defaults", "condition-based-ok-with-defaults@2758b8910ee1");
            // condition-based negative threshold ok
            put("condition-based-negative-threshold-ok", "condition-based-negative-threshold-ok@24f088bee762");
            // min interval at uint32 max
            put("min-interval-at-uint32-max", "min-interval-at-uint32-max@f9a986f7cb66");
            // signal duplicate
            put("signal-duplicate", "signal-duplicate@8e58d152ebee");
            // catalog signal the manifest can't decode is a warning
            put("catalog-signal-the-manifest-can-t-decode-is-a-warning", "catalog-signal-the-manifest-can-t-decode-is-a-warning@8574da8f3064");
            // manifest-only signal (custom decoding) ok
            put("manifest-only-signal--custom-decoding--ok", "manifest-only-signal--custom-decoding--ok@f3d87d3097a5");
            // live gps shape: duplicates and undecodable together
            put("live-gps-shape:-duplicates-and-undecodable-together", "live-gps-shape:-duplicates-and-undecodable-together@f4ed7f97c0e7");
            // uds fetch row ok
            put("uds-fetch-row-ok", "uds-fetch-row-ok@987e47edf4b8");
            // dedupe keeps first-occurrence order
            put("dedupe-keeps-first-occurrence-order", "dedupe-keeps-first-occurrence-order@d8a948a7db67");
            put("fetch-frequency-at-int64-max-ok", "fetch-frequency-at-int64-max-ok@8e9d1fb5d2c3");
            // condition signal also collected
            put("condition-signal-also-collected", "condition-signal-also-collected@0c6879a8f72b");
        }};
        assertEquals("All 15 stage-1 golden cases must be present", 15, GOLDEN.size());

        // Load vector file and select stage-1 ok cases (non-apiOnly, no "since":"2a")
        InputStream is = getClass().getClassLoader()
                .getResourceAsStream("campaign_validation_vectors.json");
        assertNotNull("vector file not found", is);
        JsonNode root = MAPPER.readTree(is);

        CampaignSyncProcessor.CampaignSyncSink sink = buildSink();
        CampaignSyncProcessor.ManifestInfo m = defaultManifest();

        List<String> failures = new ArrayList<>();
        int checked = 0;
        for (JsonNode c : root.get("contents")) {
            if (c.has("apiOnly") && c.get("apiOnly").booleanValue()) continue;
            if (c.has("since") && "2a".equals(c.get("since").asText())) continue;
            if (c.has("since") && "2b".equals(c.get("since").asText())) continue;
            if (c.has("since") && "s4".equals(c.get("since").asText())) continue;
            if (c.has("since") && "p481".equals(c.get("since").asText())) continue; // needs python_custom_functions
            if (!c.get("ok").booleanValue()) continue;

            String name    = c.get("name").asText();
            JsonNode cNode = c.get("content");
            Map<String, AttributeValue> row = jsonToRow(cNode);

            // Add required metadata (same transformation as GoldenSyncIdPrinterTest)
            String campaignName = name.replaceAll("[^A-Za-z0-9._:-]", "-");
            row.put("campaignName",      AttributeValue.fromS(campaignName));
            row.put("campaignId",        AttributeValue.fromS("c-golden"));
            row.put("decoderManifestId", AttributeValue.fromS(BASE_NAME));
            row.put("status",            AttributeValue.fromS("RUNNING"));
            row.put("targetArn",         AttributeValue.fromS("vehicle:TEST"));

            CampaignSchemeValidator.ValidationResult vr =
                    CampaignSchemeValidator.validate(row, MANIFEST_SIGS);
            if (!vr.isOk()) {
                failures.add("Vector '" + name + "' failed validation: " + vr.errorCodes);
                continue;
            }

            CollectionScheme scheme = buildScheme(sink, row, vr, m);
            String syncId = SyncIds.schemeSyncId(campaignName, scheme);

            String expected = GOLDEN.get(campaignName);
            if (expected == null) {
                failures.add("No golden entry for '" + campaignName + "'");
            } else if (!expected.equals(syncId)) {
                failures.add("Golden mismatch for '" + name + "': expected="
                        + expected + " got=" + syncId);
            }
            checked++;
        }

        if (!failures.isEmpty()) {
            fail(failures.size() + " golden failures:\n" + String.join("\n", failures));
        }
        assertEquals("All 15 golden cases must be checked", 15, checked);
    }

    // ── FD.2: upload-condition builder output ────────────────────────────────

    /**
     * JM-B: each partition's upload tree is built from THAT partition's upload AST,
     * not from the collection-condition AST.
     * Two partitions with different upload expressions are built; each built tree is
     * asserted to equal {@code ConditionTreeBuilder.build(part.uploadConditionAst)}
     * (structural proto equality, not just hasConditionTree()).
     */
    @Test
    public void upload_tree_structural_equality_two_partitions() throws Exception {
        List<AttributeValue> partList = Arrays.asList(
                buildPartition("p1", "p1_data", 10, 1, "signal(40) > 5"),
                buildPartition("p2", "p2_data", 20, 7, "signal(100) < 50")
        );
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("dataPartitions", AttributeValue.fromL(partList));
        Map<String, AttributeValue> row = condBasedRow("two-upload-trees",
                "signal(1) > 0.3", cs, Arrays.asList(1));

        AgentFeatures features = new AgentFeatures(false, false, true);
        CampaignSchemeValidator.ValidationResult vr = validateWith(row, features);
        assertTrue("row must be valid: " + vr.errorCodes, vr.isOk());
        assertEquals("expect 2 partitions", 2, vr.partitions.size());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());
        StoreAndForwardConfiguration saf = scheme.getStoreAndForwardConfiguration();
        assertEquals(2, saf.getPartitionConfigurationCount());

        // Build expected trees directly from each partition's upload AST
        ConditionNode expectedTree0 = ConditionTreeBuilder.build(vr.partitions.get(0).uploadConditionAst);
        ConditionNode expectedTree1 = ConditionTreeBuilder.build(vr.partitions.get(1).uploadConditionAst);

        // JM-B: if the builder used the collection-condition AST for all partitions, both trees
        // would equal ConditionTreeBuilder.build(vr.conditionAst) instead, and these would fail.
        assertEquals("JM-B: partition 0 upload tree must come from partition 0 AST",
                expectedTree0, saf.getPartitionConfiguration(0).getUploadOptions().getConditionTree());
        assertEquals("JM-B: partition 1 upload tree must come from partition 1 AST",
                expectedTree1, saf.getPartitionConfiguration(1).getUploadOptions().getConditionTree());

        // Sanity: the two upload trees must be distinct (different expressions)
        assertNotEquals("the two partition upload trees must differ",
                saf.getPartitionConfiguration(0).getUploadOptions().getConditionTree(),
                saf.getPartitionConfiguration(1).getUploadOptions().getConditionTree());
    }

    /**
     * JM-A (collected case): a signal windowed only in an upload condition AND also collected
     * gets fixed_window_period_ms from the upload condition.
     * If JM-A disabled Source 2 (upload window periods), fixed_window_period_ms would be 0.
     */
    @Test
    public void upload_window_period_on_collected_signal() throws Exception {
        // signal(40) windowed in upload condition; collection condition does NOT window it
        List<AttributeValue> partList = Collections.singletonList(
                buildPartition("p1", "p1_data", 10, 1, "last_window_avg(signal(40), 7000) > 3")
        );
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("dataPartitions", AttributeValue.fromL(partList));
        // Collection condition uses signal(1) only; signal(40) is also collected
        Map<String, AttributeValue> row = condBasedRow("upload-win-collected",
                "signal(1) > 0.0", cs, Arrays.asList(40, 1));

        AgentFeatures features = new AgentFeatures(false, false, true);
        CampaignSchemeValidator.ValidationResult vr = validateWith(row, features);
        assertTrue("row must be valid: " + vr.errorCodes, vr.isOk());
        // Guard: the upload condition must have recorded the window period
        assertFalse("upload condition must have windowPeriods",
                vr.partitions.get(0).uploadConditionAst.windowPeriods().isEmpty());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());
        SignalInformation si40 = sigInfoById(scheme, 40);
        assertNotNull("signal 40 must be in scheme (collected)", si40);
        assertFalse("signal 40 is collected, not condition-only", si40.getConditionOnlySignal());
        // JM-A: if window periods from upload conditions were skipped, this would be 0
        assertEquals("JM-A: fixed_window_period_ms must come from upload condition",
                7000, si40.getFixedWindowPeriodMs());
    }

    /**
     * JM-A (condition-only case): a signal windowed only in an upload condition and NOT
     * collected gets fixed_window_period_ms from the upload condition.
     */
    @Test
    public void upload_window_period_on_condition_only_signal() throws Exception {
        // signal(44) windowed in upload condition; not collected; collection condition doesn't use it
        List<AttributeValue> partList = Collections.singletonList(
                buildPartition("p1", "p1_data", 10, 1, "prev_last_window_min(signal(44), 2500) < 10")
        );
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("dataPartitions", AttributeValue.fromL(partList));
        Map<String, AttributeValue> row = condBasedRow("upload-win-condonly",
                "signal(1) > 0.0", cs, Arrays.asList(1));

        AgentFeatures features = new AgentFeatures(false, false, true);
        CampaignSchemeValidator.ValidationResult vr = validateWith(row, features);
        assertTrue("row must be valid: " + vr.errorCodes, vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());
        SignalInformation si44 = sigInfoById(scheme, 44);
        assertNotNull("signal 44 must be in scheme (upload condition-only)", si44);
        assertTrue("signal 44 must be condition_only", si44.getConditionOnlySignal());
        // JM-A: if upload condition window periods were skipped, this would be 0
        assertEquals("JM-A: fixed_window_period_ms must come from upload condition",
                2500, si44.getFixedWindowPeriodMs());
    }

    /**
     * D3: condition-only signals are ONE ascending list (union of collection-condition-only
     * and upload-condition-only). Tests with an upload-only ID lower than a collection-only ID.
     * "two condition-only lists" mutant: old code had coll-cond-only block first, then
     * upload-cond-only block; upload-only signal 5 (< coll-only 40) would appear after 40.
     */
    @Test
    public void condition_only_one_merged_ascending_list() throws Exception {
        // Collection condition: signal(40) not collected → coll-cond-only, ID=40
        // Upload condition:     signal(5)  not collected → upload-cond-only, ID=5
        // 5 < 40 → merged ascending order: [1, 5, 40], not [1, 40, 5]
        List<AttributeValue> partList = Collections.singletonList(
                buildPartition("p1", "p1_data", 10, 1, "signal(5) < 100")
        );
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("dataPartitions", AttributeValue.fromL(partList));
        Map<String, AttributeValue> row = condBasedRow("merged-condonly",
                "signal(40) > 0.3", cs, Arrays.asList(1));

        AgentFeatures features = new AgentFeatures(false, false, true);
        CampaignSchemeValidator.ValidationResult vr = validateWith(row, features);
        assertTrue("row must be valid: " + vr.errorCodes, vr.isOk());

        CollectionScheme scheme = buildScheme(buildSink(), row, vr, defaultManifest());
        int idx1  = indexOfSigId(scheme, 1);
        int idx5  = indexOfSigId(scheme, 5);
        int idx40 = indexOfSigId(scheme, 40);

        assertTrue("signal 1 (collected) must be present", idx1 >= 0);
        assertTrue("signal 5 (upload-cond-only) must be present", idx5 >= 0);
        assertTrue("signal 40 (coll-cond-only) must be present", idx40 >= 0);

        assertTrue("collected signal 1 must precede all condition-only signals",
                idx1 < idx5 && idx1 < idx40);
        // ONE merged ascending list: upload-cond-only ID=5 comes BEFORE coll-cond-only ID=40
        // "two condition-only lists" mutant: would emit coll-cond-only (40) first, then upload (5), failing here
        assertTrue("JM-two-lists: upload-cond-only ID=5 must precede coll-cond-only ID=40 (one ascending list)",
                idx5 < idx40);

        assertTrue("signal 5 must be condition_only", scheme.getSignalInformation(idx5).getConditionOnlySignal());
        assertTrue("signal 40 must be condition_only", scheme.getSignalInformation(idx40).getConditionOnlySignal());
    }

    /**
     * A partition with uploadConditionAst=null must cause buildSchemeForPlan to throw
     * (not silently build a store-only partition).  The thrown exception is what causes
     * the row to get "INVALID: build_failed" via planForCar's catch.
     * "store-only partition built silently" mutant: old code returned a partition without
     * upload_options; this test would fail to throw.
     */
    @Test
    public void upload_null_ast_throws_build_failed() throws Exception {
        // Build a base S&F row to get a valid ValidationResult skeleton
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("dataPartitions", AttributeValue.fromL(Collections.singletonList(
                buildPartition("p1", "p1_data", 10, 1, "signal(40) > 0")
        )));
        Map<String, AttributeValue> row = condBasedRow("null-ast-test",
                "signal(1) > 0.0", cs, Arrays.asList(1, 40));
        AgentFeatures features = new AgentFeatures(false, false, true);
        CampaignSchemeValidator.ValidationResult vrBase = validateWith(row, features);
        assertTrue("base must be valid", vrBase.isOk());

        // Inject a partition with uploadConditionAst=null (defensive: validator refuses this,
        // but the builder must throw rather than silently produce a store-only partition)
        CampaignSchemeValidator.ValidatedPartition nullAstPart =
                new CampaignSchemeValidator.ValidatedPartition(
                        "p1", "p1_data", 10L * 1024 * 1024, 86400L, null);
        CampaignSchemeValidator.ValidationResult vrNullAst =
                new CampaignSchemeValidator.ValidationResult(
                        vrBase.errorCodes, vrBase.errorMessages,
                        vrBase.condition, vrBase.conditionAst,
                        vrBase.undecodableSignals, vrBase.duplicateSignals, vrBase.normalizedSignals,
                        vrBase.signalOptionsMap,
                        Collections.singletonList(nullAstPart),
                        vrBase.schemeOptions,
                        vrBase.warningCodes,
                        vrBase.includeActiveDtcs);

        try {
            buildScheme(buildSink(), row, vrNullAst, defaultManifest());
            fail("JM-store-only: buildSchemeForPlan must throw when upload AST is null");
        } catch (java.lang.reflect.InvocationTargetException e) {
            // Expected — builder threw; this is the mechanism that sets INVALID: build_failed
            assertTrue("thrown cause must be a RuntimeException",
                    e.getCause() instanceof RuntimeException);
        }
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    private static SignalInformation sigInfoById(CollectionScheme scheme, int sigId) {
        for (int i = 0; i < scheme.getSignalInformationCount(); i++) {
            if (scheme.getSignalInformation(i).getSignalId() == sigId) {
                return scheme.getSignalInformation(i);
            }
        }
        return null;
    }

    private static int indexOfSigId(CollectionScheme scheme, int sigId) {
        for (int i = 0; i < scheme.getSignalInformationCount(); i++) {
            if (scheme.getSignalInformation(i).getSignalId() == sigId) return i;
        }
        return -1;
    }

    /** Converts a JSON node (vector content) to a DynamoDB attribute map. */
    private static Map<String, AttributeValue> jsonToRow(JsonNode content) {
        Map<String, AttributeValue> row = new LinkedHashMap<>();
        content.fields().forEachRemaining(e -> row.put(e.getKey(), jsonToAttr(e.getValue())));
        return row;
    }

    private static AttributeValue jsonToAttr(JsonNode node) {
        if (node.isObject()) {
            Map<String, AttributeValue> m = new LinkedHashMap<>();
            node.fields().forEachRemaining(e -> m.put(e.getKey(), jsonToAttr(e.getValue())));
            return AttributeValue.fromM(m);
        } else if (node.isArray()) {
            List<AttributeValue> l = new ArrayList<>();
            node.elements().forEachRemaining(e -> l.add(jsonToAttr(e)));
            return AttributeValue.fromL(l);
        } else if (node.isBoolean()) {
            return AttributeValue.fromBool(node.booleanValue());
        } else if (node.isNumber()) {
            return AttributeValue.fromN(node.asText());
        } else {
            return AttributeValue.fromS(node.asText());
        }
    }

    // ── Minimal no-op DDB client ──────────────────────────────────────────────

    private static class NoopDdb implements software.amazon.awssdk.services.dynamodb.DynamoDbClient {
        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }
}
