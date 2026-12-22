package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.VehicleData;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.Before;
import org.junit.Test;

import java.nio.charset.StandardCharsets;
import java.util.List;

import static com.cms.telemetry.FWTelemetryProcessorGoldenTest.*;
import static org.junit.Assert.*;

/**
 * Whole-record size guard (security review g6-t64 cycle 1 W1). Every record {@code decodeFWTelemetry} returns,
 * telemetry and {@code uds_dtc}, is dropped and counted in {@code RECORDS_OVERSIZE} when its UTF-8 length is over
 * {@link FWTelemetryProcessor#MAX_RECORD_BYTES}, so a forged upload can't produce a record over the Kafka
 * producer's 1,048,576-byte {@code max.request.size} and stall the job.
 *
 * <p>Mutants, each caught here then reverted:
 * <pre>
 * guard removed (bytes &gt; MAX → false)    → the four oversize tests and record_one_byte_over_the_limit_is_dropped
 * bytes &gt;= MAX, not &gt;                    → record_exactly_at_the_limit_is_kept
 * RECORDS_OVERSIZE not incremented       → every oversize test (counter delta)
 * </pre>
 */
public class FWTelemetryProcessorRecordSizeTest {

    private static final String VEHICLES_TABLE = "cms-staging-storage-vehicles";
    private static final String DECODER_TABLE  = "cms-staging-decoder-manifest";
    private static final String REGION         = "us-west-2";
    private static final ObjectMapper MAPPER   = new ObjectMapper();
    private static final int FLOOD = 25_000;

    @Before
    public void setUp() {
        FWTelemetryProcessor.setDdbForTest(null);
    }

    @Test
    public void limit_is_900_kib_below_the_kafka_default() {
        assertEquals(900 * 1024, FWTelemetryProcessor.MAX_RECORD_BYTES);
        assertTrue(FWTelemetryProcessor.MAX_RECORD_BYTES < 1_048_576);
    }

    @Test
    public void distinct_signal_id_flood_is_dropped_and_counted() throws Exception {
        VehicleData.Builder b = vd("camp@h1", "dm@h1").addCapturedSignals(dbl(1, -2, 10));
        for (int k = 0; k < FLOOD; k++) b.addCapturedSignals(dbl(30_000 + k, -1, k));  // signal_<id>, distinct
        assertDroppedAndCounted(upload(b), standard(), 1);
    }

    @Test
    public void one_long_string_signal_is_dropped_and_counted() throws Exception {
        VehicleData.Builder b = vd("camp@h1", "dm@h1")
                .addCapturedSignals(dbl(1, -2, 10))
                .addCapturedSignals(str(5, -1, "x".repeat(1_000_000)));
        assertDroppedAndCounted(upload(b), standard(), 1);
    }

    @Test
    public void critical_record_with_full_samples_and_a_flood_is_dropped_and_counted() throws Exception {
        VehicleData.Builder base = vd("cms-critical-tire_blowout@h1", "dm@h1");
        for (int i = 1000; i >= 1; i--) base.addCapturedSignals(dbl(1, -i, i));
        base.addCapturedSignals(dbl(8, -1, 30.1));

        // Without the flood the record is kept, carrying samples.
        List<String> kept = decodeWith(upload(base), withCmsFields());
        assertEquals(1, kept.size());
        JsonNode rec = MAPPER.readTree(kept.get(0));
        assertEquals(1000, rec.get("samples").get("speed").size());

        VehicleData.Builder flooded = base.clone();
        for (int k = 0; k < FLOOD; k++) flooded.addCapturedSignals(dbl(30_000 + k, -1, k));
        assertDroppedAndCounted(upload(flooded), withCmsFields(), 1);
    }

    @Test
    public void oversize_dtc_records_are_dropped_too() throws Exception {
        String envelope = "{\"DetectedDTCs\":[{\"DTCAndSnapshot\":{\"dtcCodes\":[{\"DTC\":\"P"
                + "Z".repeat(1_000_000) + "\"}]}}]}";
        VehicleData.Builder b = vd("camp@h1", "dm@h1").addCapturedSignals(str(7, -1, envelope));
        // The telemetry record (envelope in signals) and the uds_dtc record (raw code kept) are both over.
        assertDroppedAndCounted(upload(b), standard(), 2);
    }

    @Test
    public void record_just_under_the_limit_is_kept() throws Exception {
        assertKeptAt(FWTelemetryProcessor.MAX_RECORD_BYTES - 1);
    }

    @Test
    public void record_exactly_at_the_limit_is_kept() throws Exception {
        assertKeptAt(FWTelemetryProcessor.MAX_RECORD_BYTES);
    }

    @Test
    public void record_one_byte_over_the_limit_is_dropped() throws Exception {
        assertDroppedAndCounted(paddedUpload(padFor(FWTelemetryProcessor.MAX_RECORD_BYTES + 1)), standard(), 1);
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    private static void assertKeptAt(int target) throws Exception {
        long[] before = FWTelemetryProcessor.recordCountersForTest();
        List<String> recs = decodeWith(paddedUpload(padFor(target)), standard());
        long[] after = FWTelemetryProcessor.recordCountersForTest();
        assertEquals(1, recs.size());
        assertEquals("record built to the byte", target, bytes(recs.get(0)));
        assertEquals("not counted oversize", 0, after[2] - before[2]);
    }

    private static void assertDroppedAndCounted(String input, FakeGoldenDdb fake, int records) {
        long[] before = FWTelemetryProcessor.recordCountersForTest();
        List<String> recs = decodeWith(input, fake);
        long[] after = FWTelemetryProcessor.recordCountersForTest();
        assertEquals("every oversize record dropped", 0, recs.size());
        assertEquals("RECORDS_OVERSIZE delta", records, after[2] - before[2]);
        assertEquals("decode did not fail", 0, after[1] - before[1]);
    }

    /** Pad length that makes the padded upload's record exactly {@code target} bytes (ASCII pad, no escaping). */
    private static int padFor(int target) throws Exception {
        List<String> probe = decodeWith(paddedUpload(1), standard());
        assertEquals(1, probe.size());
        return target - (bytes(probe.get(0)) - 1);
    }

    /** A non-critical upload whose record grows by one byte per pad character (one string signal). */
    private static String paddedUpload(int padLen) throws Exception {
        return upload(vd("camp@h1", "dm@h1")
                .addCapturedSignals(dbl(1, -2, 10))
                .addCapturedSignals(str(5, -1, "x".repeat(padLen))));
    }

    private static String upload(VehicleData.Builder b) throws Exception {
        return env("VINKNOWN", 5000, b64(snappy(b.build().toByteArray())));
    }

    private static List<String> decodeWith(String input, FakeGoldenDdb fake) {
        FWTelemetryProcessor.setDdbForTest(fake);
        return FWTelemetryProcessor.decodeFWTelemetry(input, VEHICLES_TABLE, DECODER_TABLE, REGION);
    }

    private static int bytes(String s) {
        return s.getBytes(StandardCharsets.UTF_8).length;
    }
}
