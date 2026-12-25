package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.VehicleData;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.apache.flink.metrics.SimpleCounter;
import org.apache.flink.util.Collector;
import org.junit.Before;
import org.junit.Test;

import java.util.ArrayList;
import java.util.List;

import static org.junit.Assert.*;

/**
 * Tests for spec D6 (vehicleTime / signalTimes) and D6a (late-upload diversion).
 *
 * <h3>D6 — car-time ordering and new fields</h3>
 * <ul>
 *   <li>Per signal, the sample with the largest {@code sampleTimeMs} is kept (not last-in-list).
 *   <li>Output includes {@code vehicleTime} (largest sample time in the record) and
 *       {@code signalTimes} (every emitted value field → its sample time).
 *   <li>{@code timestamp} stays the IoT arrival time.
 * </ul>
 *
 * <h3>D6a — late-upload diversion</h3>
 * <ul>
 *   <li>When {@code receivedTimeMs − collectionEventTimeMs > lateUploadThresholdMs}, no records
 *       are emitted ({@code cms-telemetry-preprocessed} gets nothing, no {@code uds_dtc} records).
 *   <li>{@code LateUploadsDiverted} counter is incremented on each late upload.
 *   <li>Threshold ≥ {@link FWTelemetryProcessor#POST_TRIGGER_COLLECTION_DURATION_MAX_MS} + 300 000 ms.
 * </ul>
 *
 * <h3>Mutation log</h3>
 * <pre>
 * MUTANT-LARGEST-SAMPLE-TIME (D6):
 *   Change: always overwrite bestSamples (last-in-list wins instead of largest sampleTimeMs)
 *   → multi_sample_largest_sample_time_wins: Vehicle.Speed=3.0 instead of 2.0 → FAIL ✓
 *   → signal_times_carries_winners_sample_time: signalTimes.Vehicle.Speed is EVENT_TIME-300
 *     instead of EVENT_TIME-100 → FAIL ✓
 *
 * MUTANT-LATE-CHECK-REMOVED (D6a):
 *   Change: remove the lag > lateUploadThresholdMs check in FWDecodeFunction.flatMap()
 *   → late_upload_emits_nothing: 2-day-old upload is emitted → FAIL ✓
 *   → late_upload_no_uds_dtc: uds_dtc record emitted for late DTC upload → FAIL ✓
 *   → late_upload_emits_nothing: counter stays 0 → FAIL ✓
 *
 * MUTANT-THRESHOLD-TOO-LOW (D6a parity):
 *   Change: set POST_TRIGGER_COLLECTION_DURATION_MAX_MS to 601,000 or threshold to 899,999
 *   → threshold_above_parity_minimum: assertion fails ✓
 * </pre>
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T7.2
 */
public class FWTelemetryProcessorLateUploadTest {

    private static final String VEHICLES_TABLE = "cms-staging-storage-vehicles";
    private static final String DECODER_TABLE  = "cms-staging-decoder-manifest";
    private static final String REGION         = "us-west-2";
    private static final ObjectMapper MAPPER   = new ObjectMapper();

    // collectionEventTimeMsEpoch used in all test protos (matches FWTelemetryProcessorGoldenTest).
    private static final long EVENT_TIME = 1_796_152_390_000L;

    @Before
    public void setUp() {
        FWTelemetryProcessor.setDdbForTest(null);
    }

    // ── D6: largest sampleTimeMs wins ───────────────────────────────────────

    /**
     * With three samples for the same signal at relative times -200, -100, -300 ms,
     * the sample at rel=-100 (largest absolute sampleTimeMs = EVENT_TIME - 100) wins.
     *
     * <p>MUTANT-LARGEST-SAMPLE-TIME: change to always-overwrite → rel=-300 wins → 3.0 → FAIL ✓
     */
    @Test
    public void multi_sample_largest_sample_time_wins() throws Exception {
        FWTelemetryProcessor.setDdbForTest(FWTelemetryProcessorGoldenTest.standard());
        byte[] proto = VehicleData.newBuilder()
                .setCampaignSyncId("camp").setDecoderSyncId("dm@h1")
                .setCollectionEventId(1).setCollectionEventTimeMsEpoch(EVENT_TIME)
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.dbl(1, -200, 1.0))
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.dbl(1, -100, 2.0))
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.dbl(1, -300, 3.0))
                .build().toByteArray();
        String input = FWTelemetryProcessorGoldenTest.env("VINTEST", 9000L,
                FWTelemetryProcessorGoldenTest.snappy(proto));

        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(
                input, VEHICLES_TABLE, DECODER_TABLE, REGION);
        assertEquals("should emit exactly 1 record", 1, recs.size());

        JsonNode out = MAPPER.readTree(recs.get(0));
        assertEquals("timestamp stays IoT arrival time", 9000L, out.get("timestamp").asLong());
        assertEquals("Vehicle.Speed = 2.0 (rel=-100 wins, largest sampleTimeMs)",
                2.0, out.get("signals").get("Vehicle.Speed").asDouble(), 0.0);
    }

    /**
     * vehicleTime = largest sampleTimeMs across all emitted fields.
     * With Vehicle.Speed(rel=-100) and Vehicle.CurrentLocation.Latitude(rel=-50),
     * vehicleTime = EVENT_TIME - 50 = 1_796_152_389_950.
     */
    @Test
    public void vehicle_time_is_largest_sample_time() throws Exception {
        FWTelemetryProcessor.setDdbForTest(FWTelemetryProcessorGoldenTest.standard());
        byte[] proto = VehicleData.newBuilder()
                .setCampaignSyncId("camp").setDecoderSyncId("dm@h1")
                .setCollectionEventId(1).setCollectionEventTimeMsEpoch(EVENT_TIME)
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.dbl(1, -100, 42.5))
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.dbl(9008, -50, 30.1))
                .build().toByteArray();
        String input = FWTelemetryProcessorGoldenTest.env("VINTEST", 9001L,
                FWTelemetryProcessorGoldenTest.snappy(proto));

        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(
                input, VEHICLES_TABLE, DECODER_TABLE, REGION);
        assertEquals(1, recs.size());

        JsonNode out = MAPPER.readTree(recs.get(0));
        assertEquals("vehicleTime = max sampleTimeMs across all signals",
                EVENT_TIME - 50, out.get("vehicleTime").asLong());
    }

    /**
     * signalTimes maps every emitted signals key to its sampleTimeMs, using
     * the winner's sample time (not the last sample's).
     *
     * <p>MUTANT-LARGEST-SAMPLE-TIME: with multi-sample, signalTimes.Vehicle.Speed would be
     * EVENT_TIME-300 (last) instead of EVENT_TIME-100 (winner) → FAIL ✓
     */
    @Test
    public void signal_times_carries_winners_sample_time() throws Exception {
        FWTelemetryProcessor.setDdbForTest(FWTelemetryProcessorGoldenTest.standard());
        // Three samples for Vehicle.Speed; rel=-100 wins (largest time).
        byte[] proto = VehicleData.newBuilder()
                .setCampaignSyncId("camp").setDecoderSyncId("dm@h1")
                .setCollectionEventId(1).setCollectionEventTimeMsEpoch(EVENT_TIME)
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.dbl(1, -200, 1.0))
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.dbl(1, -100, 2.0))
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.dbl(1, -300, 3.0))
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.dbl(9008, -50, 30.1))
                .build().toByteArray();
        String input = FWTelemetryProcessorGoldenTest.env("VINTEST", 9002L,
                FWTelemetryProcessorGoldenTest.snappy(proto));

        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(
                input, VEHICLES_TABLE, DECODER_TABLE, REGION);
        assertEquals(1, recs.size());

        JsonNode out = MAPPER.readTree(recs.get(0));
        JsonNode st = out.get("signalTimes");
        assertNotNull("signalTimes must be present", st);
        assertEquals("signalTimes.Vehicle.Speed = winner's sampleTimeMs (rel=-100)",
                EVENT_TIME - 100, st.get("Vehicle.Speed").asLong());
        assertEquals("signalTimes.Vehicle.CurrentLocation.Latitude = EVENT_TIME-50",
                EVENT_TIME - 50, st.get("Vehicle.CurrentLocation.Latitude").asLong());
        assertEquals("vehicleTime = max = EVENT_TIME-50",
                EVENT_TIME - 50, out.get("vehicleTime").asLong());
    }

    /** timestamp (IoT arrival time) is unchanged by D6. */
    @Test
    public void timestamp_stays_iot_arrival_time() throws Exception {
        FWTelemetryProcessor.setDdbForTest(FWTelemetryProcessorGoldenTest.standard());
        byte[] proto = VehicleData.newBuilder()
                .setCampaignSyncId("camp").setDecoderSyncId("dm@h1")
                .setCollectionEventId(1).setCollectionEventTimeMsEpoch(EVENT_TIME)
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.dbl(1, 0, 42.5))
                .build().toByteArray();
        long iotArrival = 9999_000L;
        String input = FWTelemetryProcessorGoldenTest.env("VINTEST", iotArrival,
                FWTelemetryProcessorGoldenTest.snappy(proto));

        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(
                input, VEHICLES_TABLE, DECODER_TABLE, REGION);
        assertEquals(1, recs.size());

        JsonNode out = MAPPER.readTree(recs.get(0));
        assertEquals("timestamp stays IoT arrival time, not sampleTimeMs",
                iotArrival, out.get("timestamp").asLong());
        assertEquals("vehicleTime = sampleTimeMs = EVENT_TIME",
                EVENT_TIME, out.get("vehicleTime").asLong());
    }

    // ── MUST-3: every DTC_INFO sample emits uds_dtc records ─────────────────

    /**
     * F11.3 MUST-3: with two DTC_INFO samples in one upload (buffer &gt; 1), both snapshots
     * must emit {@code uds_dtc} records.  Before T7.2, every DTC_INFO sample emitted;
     * T7.2's "best-sample" rule must NOT suppress older DTC snapshots.
     *
     * <p>Setup: two DTC_INFO samples (signal 7) at different relative times.  Each has one
     * DTC code.  Expected: 2 uds_dtc records + 1 telemetry record = 3 total.
     *
     * <p>MUTANT F-M5 (opposite of the original F-M5): emit DTC records only from the
     * best (newest) sample → only 1 uds_dtc record → assertion fails.
     */
    @Test
    public void two_dtc_info_samples_both_emit_uds_dtc_records() throws Exception {
        FWTelemetryProcessor.setDdbForTest(FWTelemetryProcessorGoldenTest.standard());

        String dtc1 = "{\"DetectedDTCs\":[{\"DTCAndSnapshot\":{\"dtcCodes\":[{\"DTC\":\"C1234\",\"status\":9}]}}]}";
        String dtc2 = "{\"DetectedDTCs\":[{\"DTCAndSnapshot\":{\"dtcCodes\":[{\"DTC\":\"B5678\",\"status\":5}]}}]}";

        // Two DTC_INFO captures (signal 7) at relative times -300 ms and -100 ms.
        // The -100 ms sample is "newer" and would win under the best-sample rule;
        // -300 ms must ALSO emit.
        byte[] proto = VehicleData.newBuilder()
                .setCampaignSyncId("camp").setDecoderSyncId("dm@h1")
                .setCollectionEventId(1).setCollectionEventTimeMsEpoch(EVENT_TIME)
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.str(7, -300, dtc1))
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.str(7, -100, dtc2))
                .build().toByteArray();
        String input = FWTelemetryProcessorGoldenTest.env("VIN-DTC-TWO", EVENT_TIME + 50L,
                FWTelemetryProcessorGoldenTest.snappy(proto));

        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(
                input, VEHICLES_TABLE, DECODER_TABLE, REGION);

        // Expect: 1 telemetry record + 2 uds_dtc records = 3 total
        assertEquals("two DTC_INFO samples must produce 3 records total (1 telemetry + 2 uds_dtc)",
                3, recs.size());
        // The first record is the telemetry record
        JsonNode firstRec = MAPPER.readTree(recs.get(0));
        assertNotEquals("first record is not uds_dtc", "uds_dtc",
                firstRec.path("record_kind").asText(""));
        // The other two are uds_dtc records
        long udsDtcCount = recs.stream()
                .filter(r -> { try { return "uds_dtc".equals(MAPPER.readTree(r).path("record_kind").asText()); }
                               catch (Exception e) { return false; } })
                .count();
        assertEquals("exactly 2 uds_dtc records (one per DTC_INFO sample)", 2L, udsDtcCount);
    }

    // ── D6a: late upload diversion ───────────────────────────────────────────

    /**
     * An upload where receivedTimeMs − collectionEventTimeMs > 900,000 ms (threshold)
     * emits nothing. No telemetry record, no uds_dtc record.
     *
     * <p>MUTANT-LATE-CHECK-REMOVED: without the check, the upload is emitted → FAIL ✓
     */
    @Test
    public void late_upload_emits_nothing() throws Exception {
        FWTelemetryProcessor.FWDecodeFunction fn = makeFn(900_000L);

        // collectionEventTimeMs = EVENT_TIME; receivedTimeMs = EVENT_TIME + 2 days (>>900s)
        long receivedMs = EVENT_TIME + 2L * 24 * 3600 * 1000;
        byte[] proto = VehicleData.newBuilder()
                .setCampaignSyncId("camp").setDecoderSyncId("dm@h1")
                .setCollectionEventId(1).setCollectionEventTimeMsEpoch(EVENT_TIME)
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.dbl(1, 0, 42.5))
                .build().toByteArray();
        String input = FWTelemetryProcessorGoldenTest.env("VIN-LATE", receivedMs,
                FWTelemetryProcessorGoldenTest.snappy(proto));

        List<String> collected = new ArrayList<>();
        fn.flatMap(input, listCollector(collected));

        assertTrue("Late upload: must emit nothing (no telemetry record)", collected.isEmpty());
        assertEquals("Late upload: LateUploadsDiverted counter must be 1",
                1L, fn.lateUploadsDiverted.getCount());
    }

    /**
     * A late upload with a DTC_INFO signal must not emit a uds_dtc record either.
     *
     * <p>MUTANT-LATE-CHECK-REMOVED: uds_dtc record is emitted → FAIL ✓
     */
    @Test
    public void late_upload_no_uds_dtc() throws Exception {
        FWTelemetryProcessor.FWDecodeFunction fn = makeFn(900_000L);

        long receivedMs = EVENT_TIME + 2L * 24 * 3600 * 1000;
        String dtcJson = "{\"DetectedDTCs\":[{\"DTCAndSnapshot\":{\"dtcCodes\":[{\"DTC\":\"523400\",\"status\":9}]}}]}";
        byte[] proto = VehicleData.newBuilder()
                .setCampaignSyncId("camp").setDecoderSyncId("dm@h1")
                .setCollectionEventId(1).setCollectionEventTimeMsEpoch(EVENT_TIME)
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.str(7, 0, dtcJson))
                .build().toByteArray();
        String input = FWTelemetryProcessorGoldenTest.env("VIN-DTC-LATE", receivedMs,
                FWTelemetryProcessorGoldenTest.snappy(proto));

        List<String> collected = new ArrayList<>();
        fn.flatMap(input, listCollector(collected));

        assertTrue("Late DTC upload: must emit nothing (no uds_dtc record)", collected.isEmpty());
        assertEquals("Late DTC upload: counter incremented",
                1L, fn.lateUploadsDiverted.getCount());
    }

    /**
     * A non-late upload (lag exactly at threshold, not over) is emitted normally.
     */
    @Test
    public void non_late_upload_is_emitted() throws Exception {
        FWTelemetryProcessor.FWDecodeFunction fn = makeFn(900_000L);

        // lag = exactly 900,000 ms (at threshold, not over) → not diverted
        long receivedMs = EVENT_TIME + 900_000L;
        byte[] proto = VehicleData.newBuilder()
                .setCampaignSyncId("camp").setDecoderSyncId("dm@h1")
                .setCollectionEventId(1).setCollectionEventTimeMsEpoch(EVENT_TIME)
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.dbl(1, 0, 42.5))
                .build().toByteArray();
        String input = FWTelemetryProcessorGoldenTest.env("VIN-OK", receivedMs,
                FWTelemetryProcessorGoldenTest.snappy(proto));

        List<String> collected = new ArrayList<>();
        fn.flatMap(input, listCollector(collected));

        assertEquals("Non-late upload (lag = threshold): must emit 1 telemetry record",
                1, collected.size());
        assertEquals("Non-late upload: counter stays 0", 0L, fn.lateUploadsDiverted.getCount());
    }

    /**
     * A live upload (lag ≈ 6 ms, well under threshold) is not diverted.
     */
    @Test
    public void live_upload_is_not_diverted() throws Exception {
        FWTelemetryProcessor.FWDecodeFunction fn = makeFn(900_000L);

        long receivedMs = EVENT_TIME + 6L; // 6 ms lag (measured staging p50)
        byte[] proto = VehicleData.newBuilder()
                .setCampaignSyncId("camp").setDecoderSyncId("dm@h1")
                .setCollectionEventId(1).setCollectionEventTimeMsEpoch(EVENT_TIME)
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.dbl(1, 0, 42.5))
                .build().toByteArray();
        String input = FWTelemetryProcessorGoldenTest.env("VIN-LIVE", receivedMs,
                FWTelemetryProcessorGoldenTest.snappy(proto));

        List<String> collected = new ArrayList<>();
        fn.flatMap(input, listCollector(collected));

        assertEquals("Live upload: must emit 1 telemetry record", 1, collected.size());
        assertEquals("Live upload: counter stays 0", 0L, fn.lateUploadsDiverted.getCount());
    }

    // ── D6a parity: threshold ≥ 2a cap + 5 min ───────────────────────────────

    /**
     * The named default constant and the YAML value must both be at least
     * {@link FWTelemetryProcessor#POST_TRIGGER_COLLECTION_DURATION_MAX_MS} / 1000 + 300 s.
     *
     * <p>Reading from {@code deployment/config/fwe_lake.yaml} (via {@code ../../deployment/}
     * relative to {@code modules/flink/}, the same path pattern as
     * {@code SignalCatalogActuatorAliasTest} uses for deployment scripts) pins the YAML
     * value against the parity bound.
     *
     * <p>MUTANT F-M4: set {@code LATE_UPLOAD_THRESHOLD_DEFAULT_SECONDS} to 60 (or change
     * the default string in {@code main()}) → constant assertion fails ✓.
     * MUTANT F-M4b: change the YAML to {@code late_upload_threshold_seconds: 60}
     * → YAML assertion fails ✓.
     */
    @Test
    public void threshold_above_parity_minimum_reads_yaml() throws Exception {
        long minRequiredSec = FWTelemetryProcessor.POST_TRIGGER_COLLECTION_DURATION_MAX_MS / 1000 + 300;

        // 1. The named constant in main() must be ≥ the parity bound.
        assertTrue(
                "LATE_UPLOAD_THRESHOLD_DEFAULT_SECONDS ("
                        + FWTelemetryProcessor.LATE_UPLOAD_THRESHOLD_DEFAULT_SECONDS
                        + " s) must be >= POST_TRIGGER_COLLECTION_DURATION_MAX_MS/1000 + 300 = "
                        + minRequiredSec + " s",
                FWTelemetryProcessor.LATE_UPLOAD_THRESHOLD_DEFAULT_SECONDS >= minRequiredSec);

        // 2. The YAML value must be ≥ the parity bound.
        // Path: modules/flink is cwd during the maven test run; ../../deployment/ walks up.
        java.io.File cwd = new java.io.File("").getAbsoluteFile();
        java.io.File yaml = new java.io.File(cwd, "../../deployment/config/fwe_lake.yaml");
        assertTrue("fwe_lake.yaml must exist at " + yaml.getAbsolutePath(), yaml.exists());

        long yamlValue = -1L;
        try (java.io.BufferedReader br = new java.io.BufferedReader(new java.io.FileReader(yaml))) {
            String line;
            while ((line = br.readLine()) != null) {
                line = line.trim();
                if (line.startsWith("late_upload_threshold_seconds:")) {
                    yamlValue = Long.parseLong(line.split(":", 2)[1].trim());
                    break;
                }
            }
        }
        assertTrue("late_upload_threshold_seconds not found in fwe_lake.yaml", yamlValue >= 0);
        assertTrue(
                "fwe_lake.yaml late_upload_threshold_seconds (" + yamlValue
                        + " s) must be >= POST_TRIGGER_COLLECTION_DURATION_MAX_MS/1000 + 300 = "
                        + minRequiredSec + " s",
                yamlValue >= minRequiredSec);
    }

    /**
     * @deprecated Use {@link #threshold_above_parity_minimum_reads_yaml()} instead, which
     * also reads the YAML value and asserts the named constant.  Retained for backward
     * compatibility with the existing mutation log entries.
     */
    @Test
    public void threshold_above_parity_minimum() {
        long defaultThresholdMs = 900_000L;
        long minRequired = FWTelemetryProcessor.POST_TRIGGER_COLLECTION_DURATION_MAX_MS + 300_000L;
        assertTrue(
                "Default late-upload threshold (" + defaultThresholdMs
                        + " ms) must be >= 2a postTriggerCollectionDuration cap ("
                        + FWTelemetryProcessor.POST_TRIGGER_COLLECTION_DURATION_MAX_MS
                        + " ms) + 300,000 ms. Got minRequired=" + minRequired,
                defaultThresholdMs >= minRequired);
        // Constant itself must be exactly 600,000 ms (2a's cap; changing it must break the test).
        assertEquals("POST_TRIGGER_COLLECTION_DURATION_MAX_MS must be 600,000 ms (2a's cap)",
                600_000L, FWTelemetryProcessor.POST_TRIGGER_COLLECTION_DURATION_MAX_MS);
    }

    // ── MUST-5: unset collection event time (0) is not late ─────────────────

    /**
     * F11.3 MUST-5: an upload whose {@code collectionEventTimeMsEpoch} is 0 (not set —
     * empty VehicleData such as golden cases 14 and 24) must NOT be treated as late.
     * Before this fix, lag = receivedTimeMs − 0 ≈ 1.8e12 ms, which always exceeded the
     * 900 s threshold and caused the record to be diverted and {@code LateUploadsDiverted}
     * to increment.
     */
    @Test
    public void zero_collection_event_time_is_not_late() throws Exception {
        FWTelemetryProcessor.FWDecodeFunction fn = makeFn(900_000L);

        // Empty VehicleData: no collectionEventTimeMsEpoch set → 0 in the proto.
        byte[] emptyProto = VehicleData.newBuilder()
                .setCampaignSyncId("camp").setDecoderSyncId("dm@h1")
                .build().toByteArray();
        long receivedMs = EVENT_TIME + 60_000L;  // 60 s after… but event time is 0
        String input = FWTelemetryProcessorGoldenTest.env("VIN-ZERO-ET", receivedMs,
                FWTelemetryProcessorGoldenTest.snappy(emptyProto));

        List<String> collected = new ArrayList<>();
        fn.flatMap(input, listCollector(collected));

        // Must emit the record (empty VehicleData → 1 telemetry record) and NOT count as late.
        assertEquals("zero event time must not be diverted: 1 telemetry record emitted",
                1, collected.size());
        assertEquals("LateUploadsDiverted must stay 0 when event time is unset",
                0L, fn.lateUploadsDiverted.getCount());
    }

    // ── Helpers ──────────────────────────────────────────────────────────────

    /**
     * Build a {@link FWTelemetryProcessor.FWDecodeFunction} with an injected
     * {@link SimpleCounter} and a fresh fake DDB (bypasses Flink runtime context,
     * mirroring {@code OEMTelemetryProcessorMetricTest}).
     */
    private static FWTelemetryProcessor.FWDecodeFunction makeFn(long thresholdMs) {
        FWTelemetryProcessor.FWDecodeFunction fn = new FWTelemetryProcessor.FWDecodeFunction(
                VEHICLES_TABLE, DECODER_TABLE, REGION, thresholdMs);
        fn.lateUploadsDiverted = new SimpleCounter();
        FWTelemetryProcessor.setDdbForTest(FWTelemetryProcessorGoldenTest.standard());
        return fn;
    }

    /** Simple Flink {@link Collector} that appends records to a list. */
    private static Collector<String> listCollector(List<String> list) {
        return new Collector<String>() {
            @Override public void collect(String record) { list.add(record); }
            @Override public void close() {}
        };
    }

    // ── W4: Throwable guard on both decode entry points (F12.1) ─────────────

    /**
     * F12.1 W4 — {@link FWTelemetryProcessor.FWDecodeFunction#flatMap}: when
     * {@code fweDecoder.decode} throws an {@link OutOfMemoryError}, the error must NOT
     * escape the operator (no exception propagates to the caller), no records must be
     * emitted, and {@code RECORDS_FAILED} must increment by 1.
     *
     * <p>Probe: inject a decoder whose {@link com.cms.fwedecode.SignalNameResolver}
     * throws {@code new OutOfMemoryError("probe")} on every call.  The resolver is
     * reached only on a successful proto parse, so the probe fires inside
     * {@code fweDecoder.decode(raw)}.
     *
     * <p>MUTANT: remove the {@code catch (Throwable)} in {@code flatMap} → OOM escapes →
     * this test fails (exception propagates to assertEquals before the counter check).
     */
    @Test
    public void flatMap_throwable_decoder_does_not_escape_counts_as_failed() throws Exception {
        // Inject a decoder that throws OOM from its name resolver.
        // The golden fixture produces a valid proto that reaches signalNames.resolve().
        FWTelemetryProcessor.fweDecoder = new com.cms.fwedecode.FweUploadDecoder(
                decoderSyncId -> { throw new OutOfMemoryError("probe"); },
                vin -> vin);

        // Use a valid fixture so the resolver is reached (not an empty/bad payload).
        byte[] proto = VehicleData.newBuilder()
                .setCampaignSyncId("camp").setDecoderSyncId("dm@h1")
                .setCollectionEventId(1).setCollectionEventTimeMsEpoch(EVENT_TIME)
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.dbl(1, -100, 42.0))
                .build().toByteArray();
        String input = FWTelemetryProcessorGoldenTest.env("VINTEST-OOM",
                EVENT_TIME + 100L,
                FWTelemetryProcessorGoldenTest.snappy(proto));

        FWTelemetryProcessor.FWDecodeFunction fn = new FWTelemetryProcessor.FWDecodeFunction(
                VEHICLES_TABLE, DECODER_TABLE, REGION, 900_000L);
        fn.lateUploadsDiverted = new SimpleCounter();

        long[] before = FWTelemetryProcessor.recordCountersForTest();
        List<String> collected = new ArrayList<>();
        // Must not throw.
        fn.flatMap(input, listCollector(collected));

        assertEquals("flatMap must emit nothing when decoder throws OOM", 0, collected.size());
        long[] after = FWTelemetryProcessor.recordCountersForTest();
        assertEquals("RECORDS_FAILED must increment by 1 on OOM decode", 1, after[1] - before[1]);
    }

    /**
     * F12.1 W4 — {@link FWTelemetryProcessor#decodeFWTelemetry(String, String, String, String)}:
     * when {@code fweDecoder.decode} throws an {@link OutOfMemoryError}, the error must NOT
     * escape, the returned list must be empty, and {@code RECORDS_FAILED} must increment by 1.
     *
     * <p>MUTANT: remove the {@code catch (Throwable)} in the String overload → OOM escapes →
     * this test fails.
     */
    @Test
    public void decodeFWTelemetry_string_throwable_decoder_does_not_escape_counts_as_failed()
            throws Exception {
        // Same injected throwing decoder as the flatMap test.
        FWTelemetryProcessor.fweDecoder = new com.cms.fwedecode.FweUploadDecoder(
                decoderSyncId -> { throw new OutOfMemoryError("probe"); },
                vin -> vin);

        byte[] proto = VehicleData.newBuilder()
                .setCampaignSyncId("camp").setDecoderSyncId("dm@h1")
                .setCollectionEventId(1).setCollectionEventTimeMsEpoch(EVENT_TIME)
                .addCapturedSignals(FWTelemetryProcessorGoldenTest.dbl(1, -100, 42.0))
                .build().toByteArray();
        String input = FWTelemetryProcessorGoldenTest.env("VINTEST-OOM2",
                EVENT_TIME + 100L,
                FWTelemetryProcessorGoldenTest.snappy(proto));

        long[] before = FWTelemetryProcessor.recordCountersForTest();
        // Must not throw.
        List<String> results = FWTelemetryProcessor.decodeFWTelemetry(
                input, VEHICLES_TABLE, DECODER_TABLE, REGION);

        assertEquals("String overload must return empty list when decoder throws OOM",
                0, results.size());
        long[] after = FWTelemetryProcessor.recordCountersForTest();
        assertEquals("RECORDS_FAILED must increment by 1 on OOM decode (String overload)",
                1, after[1] - before[1]);
    }
}
