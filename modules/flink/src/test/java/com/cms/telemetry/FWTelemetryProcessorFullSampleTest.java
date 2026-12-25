package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.CapturedSignal;
import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.PrimitiveTypeInComplexCapturedSignal;
import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.VehicleData;
import com.cms.fwedecode.Sample;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.QueryRequest;
import software.amazon.awssdk.services.dynamodb.model.QueryResponse;
import software.amazon.awssdk.services.dynamodb.model.ScanRequest;
import software.amazon.awssdk.services.dynamodb.model.ScanResponse;

import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.*;

import static com.cms.telemetry.FWTelemetryProcessorGoldenTest.*;
import static org.junit.Assert.*;

/**
 * Full-sample record for car-trigger uploads (spec 2026-12-10-critical-events-stage-2 D6 "Full samples", T6.4).
 *
 * <p>A {@code cms-critical-*} upload's record gains {@code samples}: per CMS field ({@code json_field}), every sample
 * in car-time order as {@code {"t": <sampleTimeMs>, "v": <value>}}, at most
 * {@link FWTelemetryProcessor#FULL_SAMPLE_CAP_PER_SIGNAL} per field and
 * {@link FWTelemetryProcessor#FULL_SAMPLE_TOTAL_CAP} / {@link FWTelemetryProcessor#FULL_SAMPLE_BYTE_BUDGET} in total
 * (newest kept; the count dropped is {@code samplesDropped}; inputs with no field are {@code samplesUnmapped}).
 * Every other campaign's record is byte-identical to the pre-T6.4 code: the fixture
 * {@code fwe-decode-parity/full-sample-noncritical-golden.jsonl} was generated from {@code wip/critical-events-stage-2-r6}
 * before the change (regenerate only with {@code -Dfullsample.golden.write=<path>}, and only for an intended change).
 *
 * <p>Mutants (T6.4), each caught here then reverted:
 * <pre>
 * M1 samples emitted for every campaign (prefix check → true)  → noncritical golden fails
 * M2 bound removed (cap check skipped)                          → bound test fails
 * M3 samples not sorted by car time                             → order test fails
 * M4 oldest kept instead of newest when over the cap            → bound test fails
 * M5 prefix match case-insensitive                              → noncritical golden fails (CMS-CRITICAL- case)
 * M6 samplesDropped not written                                 → bound test fails
 * </pre>
 * (Run 2026-12-12: all six caught; M1 also fails existing_golden_cases_carry_no_samples and the only-by-samples test.)
 *
 * <p>Review g6-t64 cycle 1 (W1 total bounds, W2 json_field keys, S2 ties, S3 summed drops). Mutants, each caught
 * here then reverted (run 2026-12-12):
 * <pre>
 * total count cap removed (over = 0)              → many_signal_upload…, dropped_count_sums…
 * byte budget removed                             → byte_budget_bounds_samples_oldest_first (was long_string_samples…)
 * unstable tie comparator (.thenComparing(→ 1))   → samples_at_the_same_car_time_keep_upload_order
 * dropped += from → dropped = from                → dropped_count_sums… (and the per-signal bound test)
 * keyed by VSS path, not json_field               → keyed_by_json_field…, carries_every_sample…, 5 more
 * unmapped inputs kept under their signal name    → keyed_by_json_field…, many_signal_upload…, 2 more
 * samplesUnmapped not written                     → keyed_by_json_field…, carries_every_sample…, many_signal_upload…
 * complex-typed sample not excluded               → keyed_by_json_field…
 * cross-signal drop not in car-time order         → many_signal_upload…, byte_budget_bounds…, dropped_count_sums…
 * byte-budget drops not added to samplesDropped   → byte_budget_bounds…
 * </pre>
 *
 * <p>Review g6-t64 cycle 2 (W1 shared json_field, S1 byte arithmetic, S2 cross-field tie). Mutants, each caught
 * here then reverted (run 2026-12-13):
 * <pre>
 * merge overwrite (group by path, putArray(field))   → two_paths_sharing_a_json_field_merge_into_one_series
 * byte count starts at 0, not 1                      → byte_budget_keeps_the_newest_samples_that_fit_to_the_byte
 * key + 2, not + 3 (on add; and on add and release)  → byte_budget_keeps_the_newest_samples_that_fit_to_the_byte
 * bytes &gt;= budget, not &gt;                             → byte_budget_empties_a_whole_field_and_keeps_exactly_the_budget
 * emptied field's key bytes not released             → byte_budget_empties_a_whole_field_and_keeps_exactly_the_budget
 * cross-field tie-break removed (.thenComparingInt(f -&gt; 0)) → cross_field_tie_at_the_drop_boundary_drops_in_upload_order
 * </pre>
 *
 * <p>Security review g6-t64 cycle 1 S1: string samples never enter {@code samples} (counted in samplesUnmapped).
 * With doubles only, the production byte budget can't bind under the count caps, so the byte-budget tests (the
 * string-valued ones above, reworked to double values) drive {@code addFullSamples(out, samples, budget)} at
 * {@code TEST_BUDGET}. Mutant {@code || s.isString()} removed → string_samples_under_a_json_field… The
 * whole-record size guard (W1) is tested in FWTelemetryProcessorRecordSizeTest.
 */
public class FWTelemetryProcessorFullSampleTest {

    private static final String VEHICLES_TABLE = "cms-staging-storage-vehicles";
    private static final String DECODER_TABLE  = "cms-staging-decoder-manifest";
    private static final String REGION         = "us-west-2";
    private static final ObjectMapper MAPPER   = new ObjectMapper();
    private static final String NONCRITICAL_GOLDEN = "/fwe-decode-parity/full-sample-noncritical-golden.jsonl";
    private static final long EVENT_MS = 1_796_152_390_000L;

    /** Campaign sync IDs that are not car-trigger campaigns, including near misses of the prefix. */
    private static final List<String> NON_CRITICAL_CAMPAIGNS = Arrays.asList(
            null,                              // no campaignSyncId key (MQTT direct)
            "camp",
            "cms-safety-hard-brake@h1",
            "uds-dtc-ecu1@h1",
            "cms-critical@h1",                 // no trailing dash
            "cms-criticaltire_blowout@h1",
            "CMS-CRITICAL-tire_blowout@h1",    // case differs
            "x-cms-critical-tire_blowout@h1",  // prefix not at the start
            " cms-critical-tire_blowout@h1",   // leading space
            "@cms-critical-tire_blowout",      // base name is ""
            "cms-agent-features-default@h1");

    @Before
    public void setUp() {
        FWTelemetryProcessor.setDdbForTest(null);
    }

    // ── Golden: every other campaign's record is byte-identical to today ──────

    @Test
    public void non_critical_records_are_byte_identical_to_pre_t64() throws Exception {
        List<String> actual = new ArrayList<>();
        for (String campaign : NON_CRITICAL_CAMPAIGNS) {
            actual.addAll(decode(multiSampleUpload(campaign, "VINKNOWN", 2000)));
            actual.addAll(decode(multiSampleUpload(campaign, "VIN-OTHER", 2001)));
        }
        String writePath = System.getProperty("fullsample.golden.write");
        if (writePath != null && !writePath.isBlank()) {
            Files.write(Paths.get(writePath), (String.join("\n", actual) + "\n").getBytes(StandardCharsets.UTF_8));
        }
        List<String> expected;
        try (InputStream is = getClass().getResourceAsStream(NONCRITICAL_GOLDEN)) {
            assertNotNull("fixture missing: " + NONCRITICAL_GOLDEN, is);
            expected = readNonBlankLines(is);
        }
        assertEquals("record count", expected.size(), actual.size());
        for (int i = 0; i < expected.size(); i++) {
            assertEquals("record " + i + " byte-identical", expected.get(i), actual.get(i).trim());
            assertFalse("record " + i + " has no samples", actual.get(i).contains("\"samples\""));
        }
    }

    @Test
    public void existing_golden_cases_carry_no_samples() throws Exception {
        for (String rec : runAllCases()) {
            assertFalse(rec, rec.contains("\"samples\""));
            assertFalse(rec, rec.contains("\"samplesDropped\""));
        }
    }

    // ── Full samples for cms-critical-* ──────────────────────────────────────

    @Test
    public void critical_record_carries_every_sample_per_cms_field_in_car_time_order() throws Exception {
        List<String> recs = decodeWith(multiSampleUpload("cms-critical-tire_blowout@h1", "VINKNOWN", 2000), withCmsFields());
        assertEquals(1, recs.size());
        JsonNode rec = MAPPER.readTree(recs.get(0));
        JsonNode samples = rec.get("samples");
        assertNotNull("samples present", samples);
        // Keyed by json_field (Vehicle.Speed → speed, Latitude → lat); the unmapped trigger signal is left out.
        assertEquals(Set.of("speed", "lat"), fieldNames(samples));
        assertEquals("trigger sample counted as unmapped", 1, rec.get("samplesUnmapped").asInt());

        JsonNode speed = samples.get("speed");
        assertEquals(3, speed.size());
        // captured rel -200 (1.0), -100 (2.0), -300 (3.0) → car-time order -300, -200, -100
        assertSample(speed.get(0), EVENT_MS - 300, 3.0);
        assertSample(speed.get(1), EVENT_MS - 200, 1.0);
        assertSample(speed.get(2), EVENT_MS - 100, 2.0);
        assertSample(samples.get("lat").get(0), EVENT_MS - 50, 30.1);

        // The newest sample per field matches signals / signalTimes (same as every other record).
        assertEquals(2.0, rec.get("signals").get("Vehicle.Speed").asDouble(), 0.0);
        assertEquals(EVENT_MS - 100, rec.get("signalTimes").get("speed").asLong());
        assertNull("nothing dropped under the cap", rec.get("samplesDropped"));
    }

    /** W2: the engine reads by json_field only, so no VSS path, signal_&lt;id&gt; or signal_0 key reaches samples. */
    @Test
    public void samples_are_keyed_by_json_field_and_unmapped_inputs_are_counted() throws Exception {
        VehicleData.Builder b = vd("cms-critical-tire_blowout@h1", "dm@h1")
                .addCapturedSignals(dbl(1, -30, 11))                   // Vehicle.Speed → speed
                .addCapturedSignals(dbl(9999, -20, 5))                 // unknown ID → signal_9999 (unmapped)
                .addCapturedSignals(dbl(9999, -10, 6))
                .addCapturedSignals(CapturedSignal.newBuilder().setRelativeTimeMs(-5)   // complex → signal_0
                        .setPrimitiveTypeInSignal(PrimitiveTypeInComplexCapturedSignal.newBuilder().setSignalId(1).build())
                        .setDoubleValue(7.0).build())
                .addCapturedSignals(str(5, -1, "go"));                 // resolved, no json_field (unmapped)
        JsonNode rec = MAPPER.readTree(decodeWith(env("VINKNOWN", 5000, b64(snappy(b.build().toByteArray()))),
                withCmsFields()).get(0));
        assertTrue("legacy signal_ keys still in signals", rec.get("signals").has("signal_9999"));
        JsonNode samples = rec.get("samples");
        assertEquals(Set.of("speed"), fieldNames(samples));
        assertEquals("complex sample of signal 1 is not a speed sample", 1, samples.get("speed").size());
        assertSample(samples.get("speed").get(0), EVENT_MS - 30, 11.0);
        assertEquals(4, rec.get("samplesUnmapped").asInt());
        assertNull(rec.get("samplesDropped"));

        // With no catalog mapping at all, every input is unmapped and samples is empty.
        JsonNode none = MAPPER.readTree(decode(env("VINKNOWN", 5000, b64(snappy(b.build().toByteArray())))).get(0));
        assertEquals(0, none.get("samples").size());
        assertEquals(5, none.get("samplesUnmapped").asInt());
    }

    @Test
    public void fully_mapped_upload_has_no_samples_unmapped_key() throws Exception {
        VehicleData.Builder b = vd("cms-critical-tire_blowout@h1", "dm@h1")
                .addCapturedSignals(dbl(1, -2, 1)).addCapturedSignals(dbl(9008, -1, 30.1));
        String raw = decodeWith(env("VINKNOWN", 5000, b64(snappy(b.build().toByteArray()))), withCmsFields()).get(0);
        assertFalse(raw, raw.contains("\"samplesUnmapped\""));
        assertEquals(Set.of("speed", "lat"), fieldNames(MAPPER.readTree(raw).get("samples")));
    }

    @Test
    public void critical_record_differs_from_a_non_critical_one_only_by_samples() throws Exception {
        ObjectNode crit = (ObjectNode) MAPPER.readTree(
                decodeWith(multiSampleUpload("cms-critical-tire_blowout@h1", "VINKNOWN", 2000), withCmsFields()).get(0));
        ObjectNode other = (ObjectNode) MAPPER.readTree(
                decodeWith(multiSampleUpload("camp-tire_blowout@h1", "VINKNOWN", 2000), withCmsFields()).get(0));
        crit.remove("samples");
        crit.remove("samplesUnmapped");
        crit.put("campaignSyncId", "camp-tire_blowout");
        assertEquals(MAPPER.writeValueAsString(other), MAPPER.writeValueAsString(crit));
    }

    /** S2: samples at the same car time keep upload order (List.sort is stable). */
    @Test
    public void samples_at_the_same_car_time_keep_upload_order() throws Exception {
        VehicleData.Builder b = vd("cms-critical-tire_blowout@h1", "dm@h1");
        b.addCapturedSignals(dbl(1, -100, 1)).addCapturedSignals(dbl(1, -100, 2)).addCapturedSignals(dbl(1, -100, 3));
        // 50 samples over 10 car times in shuffled upload order: enough for TimSort to merge runs.
        for (int i = 0; i < 50; i++) b.addCapturedSignals(dbl(9008, -(i * 7919L % 10) - 1, i));
        JsonNode samples = MAPPER.readTree(decodeWith(env("VINKNOWN", 5000, b64(snappy(b.build().toByteArray()))),
                withCmsFields()).get(0)).get("samples");
        JsonNode speed = samples.get("speed");
        for (int i = 0; i < 3; i++) assertSample(speed.get(i), EVENT_MS - 100, i + 1);
        JsonNode lat = samples.get("lat");
        assertEquals(50, lat.size());
        for (int i = 1; i < lat.size(); i++) {
            long t0 = lat.get(i - 1).get("t").asLong(), t1 = lat.get(i).get("t").asLong();
            assertTrue("car-time order at " + i, t0 <= t1);
            if (t0 == t1) assertTrue("upload order at tie " + i, lat.get(i - 1).get("v").asDouble() < lat.get(i).get("v").asDouble());
        }
    }

    @Test
    public void critical_record_bounds_samples_per_signal_keeping_the_newest() throws Exception {
        int cap = FWTelemetryProcessor.FULL_SAMPLE_CAP_PER_SIGNAL;
        int extra = 5;
        VehicleData.Builder b = vd("cms-critical-wheel_vibration_severe@h1", "dm@h1");
        // Oldest first: rel -(cap+extra) .. -1, value = rel.
        for (int i = cap + extra; i >= 1; i--) b.addCapturedSignals(dbl(1, -i, -i));
        b.addCapturedSignals(dbl(9008, -1, 30.1)); // a second signal under the cap is untouched
        JsonNode rec = MAPPER.readTree(decodeWith(env("VINKNOWN", 3000, b64(snappy(b.build().toByteArray()))),
                withCmsFields()).get(0));
        JsonNode speed = rec.get("samples").get("speed");
        assertEquals("bounded at the cap", cap, speed.size());
        assertSample(speed.get(0), EVENT_MS - cap, -cap);            // oldest kept is the cap-th newest
        assertSample(speed.get(cap - 1), EVENT_MS - 1, -1.0);         // newest kept
        assertEquals(1, rec.get("samples").get("lat").size());
        assertEquals("dropped count", extra, rec.get("samplesDropped").asInt());
    }

    /**
     * S3: two signals over the per-signal cap, so samplesDropped must sum across them. Both then exceed the total
     * cap together, which drops the oldest across signals: each keeps its newest TOTAL/2.
     */
    @Test
    public void dropped_count_sums_across_signals_over_the_cap() throws Exception {
        int cap = FWTelemetryProcessor.FULL_SAMPLE_CAP_PER_SIGNAL;
        int total = FWTelemetryProcessor.FULL_SAMPLE_TOTAL_CAP;
        VehicleData.Builder b = vd("cms-critical-wheel_vibration_severe@h1", "dm@h1");
        for (int i = cap + 7; i >= 1; i--) b.addCapturedSignals(dbl(9008, -i, -i));  // lat first in upload order
        for (int i = cap + 5; i >= 1; i--) b.addCapturedSignals(dbl(1, -i, -i));
        JsonNode rec = MAPPER.readTree(decodeWith(env("VINKNOWN", 3000, b64(snappy(b.build().toByteArray()))),
                withCmsFields()).get(0));
        JsonNode samples = rec.get("samples");
        for (String f : List.of("speed", "lat")) {
            assertEquals(f, total / 2, samples.get(f).size());
            assertSample(samples.get(f).get(0), EVENT_MS - total / 2, -(total / 2));
            assertSample(samples.get(f).get(total / 2 - 1), EVENT_MS - 1, -1);
        }
        assertEquals("7 + 5 over the per-signal cap, then 2 x cap - total", 7 + 5 + (2 * cap - total),
                rec.get("samplesDropped").asInt());
    }

    /**
     * W1: a many-signal upload (20 mapped signals x the per-signal cap = 60,000 samples) is cut to the total cap,
     * newest kept overall, and the whole record stays under 512 KB (half the 1 MB Kafka limit).
     */
    @Test
    public void many_signal_upload_is_bounded_in_total_keeping_the_newest_overall() throws Exception {
        int signals = 20, per = FWTelemetryProcessor.FULL_SAMPLE_CAP_PER_SIGNAL;
        int total = FWTelemetryProcessor.FULL_SAMPLE_TOTAL_CAP;
        VehicleData.Builder b = vd("cms-critical-tire_blowout@h1", "dm@h1");
        // Signal k, sample j at rel -(1 + j*signals + k): every car time distinct, oldest last.
        for (int j = per - 1; j >= 0; j--)
            for (int k = 0; k < signals; k++) b.addCapturedSignals(dbl(S_BASE + k, -(1 + (long) j * signals + k), j));
        for (int k = 0; k < 50; k++) b.addCapturedSignals(dbl(20_000 + k, -1, k));  // signal_<id>, unmapped
        String raw = decodeWith(env("VINKNOWN", 6000, b64(snappy(b.build().toByteArray()))), manySignals(signals, 0)).get(0);
        assertTrue("record " + raw.length() + " bytes < 512 KB", raw.getBytes(StandardCharsets.UTF_8).length < 512 * 1024);
        JsonNode rec = MAPPER.readTree(raw);
        JsonNode samples = rec.get("samples");
        assertTrue(MAPPER.writeValueAsBytes(samples).length <= FWTelemetryProcessor.FULL_SAMPLE_BYTE_BUDGET);
        assertEquals(signals, samples.size());
        int kept = 0;
        long oldest = Long.MAX_VALUE;
        for (JsonNode arr : samples) {
            assertEquals(total / signals, arr.size());
            kept += arr.size();
            oldest = Math.min(oldest, arr.get(0).get("t").asLong());
        }
        assertEquals("total cap", total, kept);
        assertEquals("newest kept overall", EVENT_MS - total, oldest);
        assertEquals(signals * per - total, rec.get("samplesDropped").asInt());
        assertEquals(50, rec.get("samplesUnmapped").asInt());
    }

    /**
     * Security review g6-t64 cycle 1 S1: a string-typed sample never enters {@code samples}, even when its name
     * maps to a json_field, because the scalar path writes only doubles to a json_field. Both a string under a
     * double field (the probe's {@code "1e9"} as Vehicle.Speed) and a string-only mapped field are counted in
     * samplesUnmapped. MUTANT: drop {@code || s.isString()} → speed gains the string sample and text0 appears.
     */
    @Test
    public void string_samples_under_a_json_field_are_counted_unmapped_not_sampled() throws Exception {
        VehicleData.Builder b = vd("cms-critical-tire_blowout@h1", "dm@h1")
                .addCapturedSignals(dbl(1, -30, 11))          // Vehicle.Speed → speed (double, kept)
                .addCapturedSignals(str(1, -40, "1e9"))       // Vehicle.Speed as a string, older (unmapped)
                .addCapturedSignals(str(200, -15, "abc"))     // Vehicle.Test.Text0 → text0, string-only (unmapped)
                .addCapturedSignals(str(200, -10, "def"));
        JsonNode rec = MAPPER.readTree(decodeWith(env("VINKNOWN", 5000, b64(snappy(b.build().toByteArray()))),
                manySignals(0, 1)).get(0));
        JsonNode samples = rec.get("samples");
        assertEquals(Set.of("speed"), fieldNames(samples));
        assertEquals(1, samples.get("speed").size());
        assertSample(samples.get("speed").get(0), EVENT_MS - 30, 11.0);
        assertTrue(samples.get("speed").get(0).get("v").isNumber());
        assertEquals(3, rec.get("samplesUnmapped").asInt());
        assertNull(rec.get("samplesDropped"));
        // The scalar path agrees: speed comes from the double, text0 is in signals only.
        assertEquals(11.0, rec.get("speed").asDouble(), 0.0);
        assertNull(rec.get("text0"));
    }

    /**
     * The byte budget cuts double samples oldest first across fields, counted in samplesDropped. With doubles only
     * the production budget can't bind under the count caps, so this drives the budget overload directly.
     */
    @Test
    public void byte_budget_bounds_samples_oldest_first() throws Exception {
        int budget = 4096, signals = 2, per = 200;
        loadFields(signals);
        List<Sample> in = new ArrayList<>();
        for (int j = per - 1; j >= 0; j--)
            for (int k = 0; k < signals; k++) in.add(dsample(k, EVENT_MS - (1 + (long) j * signals + k), j));
        ObjectNode out = MAPPER.createObjectNode();
        FWTelemetryProcessor.addFullSamples(out, in, budget);
        JsonNode samples = out.get("samples");
        int bytes = len(samples);
        int itemLen = len(item(EVENT_MS - 1, 199.0));
        assertTrue(bytes + " <= budget", bytes <= budget);
        assertTrue(bytes + " within one item of the budget", bytes > budget - (itemLen + 1));
        int kept = 0;
        long oldest = Long.MAX_VALUE;
        for (JsonNode arr : samples) {
            kept += arr.size();
            oldest = Math.min(oldest, arr.get(0).get("t").asLong());
        }
        assertTrue("budget binds", kept < signals * per);
        assertEquals("newest kept overall", EVENT_MS - kept, oldest);
        assertEquals(signals * per - kept, out.get("samplesDropped").asInt());
    }

    /**
     * Review g6-t64 cycle 2 W1: two VSS paths whose catalog rows share a json_field (a synthetic pair, IDs 300/301;
     * on VSS 6.1 the two real paths no longer share {@code engineTemp}) give one merged series holding every sample of
     * both, in car time, a cross-path tie kept in upload order.
     */
    @Test
    public void two_paths_sharing_a_json_field_merge_into_one_series() throws Exception {
        FakeGoldenDdb fake = withCatalog(
                new String[] {"300", "Vehicle.CMS.Powertrain.Engine.Temperature", "engineTemp"},
                new String[] {"301", "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature", "engineTemp"});
        VehicleData.Builder b = vd("cms-critical-engine_overheat@h1", "dm@h1")
                .addCapturedSignals(dbl(300, -40, 1))
                .addCapturedSignals(dbl(301, -30, 2))
                .addCapturedSignals(dbl(301, -20, 3))   // tie at -20: 301 uploaded first
                .addCapturedSignals(dbl(300, -20, 4))
                .addCapturedSignals(dbl(300, -10, 5))
                .addCapturedSignals(dbl(301, -50, 6));
        JsonNode rec = MAPPER.readTree(decodeWith(env("VINKNOWN", 5000, b64(snappy(b.build().toByteArray()))), fake).get(0));
        JsonNode samples = rec.get("samples");
        assertEquals(Set.of("engineTemp"), fieldNames(samples));
        JsonNode series = samples.get("engineTemp");
        assertEquals("every sample of both paths", 6, series.size());
        long[] t = {-50, -40, -30, -20, -20, -10};
        double[] v = {6, 1, 2, 3, 4, 5};
        for (int i = 0; i < t.length; i++) assertSample(series.get(i), EVENT_MS + t[i], v[i]);
        assertNull(rec.get("samplesDropped"));
        assertNull(rec.get("samplesUnmapped"));
    }

    /**
     * Review g6-t64 cycle 2 S1: the byte budget binds exactly. The kept samples serialize to budget + 1 minus the
     * next-oldest dropped item, so one byte of under-count (start at 0, a key counted 1 short) keeps that item.
     */
    @Test
    public void byte_budget_keeps_the_newest_samples_that_fit_to_the_byte() throws Exception {
        int budget = TEST_BUDGET;
        loadFields(1);
        int itemLen = len(item(EVENT_MS - 1, 1.0));
        ObjectNode expected = keptSeries("s0", budget + 1 - (itemLen + 1));
        int n = expected.get("s0").size();
        ObjectNode next = item(EVENT_MS - (n + 1), 1.0);
        List<Sample> in = new ArrayList<>();
        in.add(dsample(0, EVENT_MS - (n + 2), 1.0));
        in.add(dsample(0, EVENT_MS - (n + 1), 1.0));
        for (JsonNode s : expected.get("s0")) in.add(dsample(0, s.get("t").asLong(), s.get("v").asDouble()));
        ObjectNode out = MAPPER.createObjectNode();
        FWTelemetryProcessor.addFullSamples(out, in, budget);
        JsonNode samples = out.get("samples");
        assertEquals("kept + next item = budget + 1", budget + 1, len(samples) + itemLen + 1);
        assertAtBudgetBoundary(samples, "s0", next, budget);
        assertEquals(expected, samples);
        assertEquals(2, out.get("samplesDropped").asInt());
    }

    /**
     * S1: the budget empties a whole field (its only sample is the oldest), releasing its key bytes, and the kept
     * samples serialize to exactly the budget, so a {@code >=} check or an unreleased key drops one more.
     */
    @Test
    public void byte_budget_empties_a_whole_field_and_keeps_exactly_the_budget() throws Exception {
        int budget = TEST_BUDGET;
        loadFields(2);
        ObjectNode expected = keptSeries("s0", budget);
        int n = expected.get("s0").size();
        ObjectNode next = item(EVENT_MS - (n + 1), 1.0);
        List<Sample> in = new ArrayList<>();
        in.add(dsample(1, EVENT_MS - (n + 50), 1.0));    // s1: oldest, dropped first, empties the field
        in.add(dsample(0, EVENT_MS - (n + 1), 1.0));
        for (JsonNode s : expected.get("s0")) in.add(dsample(0, s.get("t").asLong(), s.get("v").asDouble()));
        ObjectNode out = MAPPER.createObjectNode();
        FWTelemetryProcessor.addFullSamples(out, in, budget);
        JsonNode samples = out.get("samples");
        assertEquals("exactly the budget", budget, len(samples));
        assertAtBudgetBoundary(samples, "s0", next, budget);
        assertEquals("s1 emptied and omitted", expected, samples);
        assertEquals(2, out.get("samplesDropped").asInt());
    }

    /**
     * Review g6-t64 cycle 2 S2: two fields' samples share the oldest car time exactly at the total-cap drop
     * boundary. Upload order breaks the tie (lat uploaded first, so lat's is dropped), not field order (speed is
     * seen first in the upload).
     */
    @Test
    public void cross_field_tie_at_the_drop_boundary_drops_in_upload_order() throws Exception {
        int total = FWTelemetryProcessor.FULL_SAMPLE_TOTAL_CAP;
        long tie = -10_000;
        VehicleData.Builder b = vd("cms-critical-tire_blowout@h1", "dm@h1")
                .addCapturedSignals(dbl(1, -1, 0))          // speed seen first
                .addCapturedSignals(dbl(9008, tie, 100))       // lat at the tie, uploaded first
                .addCapturedSignals(dbl(1, tie, 200));      // speed at the tie
        for (int j = 0; j < total / 2 - 2; j++) b.addCapturedSignals(dbl(1, -(2 + j), 1));
        for (int j = 0; j < total / 2; j++) b.addCapturedSignals(dbl(9008, -(3000 + j), 2));
        JsonNode rec = MAPPER.readTree(decodeWith(env("VINKNOWN", 3000, b64(snappy(b.build().toByteArray()))),
                withCmsFields()).get(0));
        JsonNode samples = rec.get("samples");
        assertEquals("one over the total cap", 1, rec.get("samplesDropped").asInt());
        assertEquals(total / 2, samples.get("speed").size());
        assertSample(samples.get("speed").get(0), EVENT_MS + tie, 200);
        assertEquals(total / 2, samples.get("lat").size());
        assertTrue("lat's tied sample dropped", samples.get("lat").get(0).get("t").asLong() > EVENT_MS + tie);
    }

    // ── VSS p243 c1 W1: samples from the converted list, keyed as the scalar path keys ───────────────

    /** Old-units snapshot: 66 (mph) converts to km/h in samples, so the newest sample equals the scalar speed. */
    @Test
    public void old_units_snapshot_speed_samples_convert_like_the_scalar_field() throws Exception {
        JsonNode rec = decodeUnits("m@old", dbl(66, -20, 50.0), dbl(66, -10, 100.0));
        JsonNode speed = rec.get("samples").get("speed");
        assertEquals(2, speed.size());
        assertEquals(VssUnitsOracle.old(66, 50.0), speed.get(0).get("v").asDouble(), 1e-9);
        assertEquals("100 mph is 160.9344 km/h", 160.9344, speed.get(1).get("v").asDouble(), 1e-9);
        assertEquals("newest sample equals the scalar field", rec.get("speed").asDouble(),
                speed.get(1).get("v").asDouble(), 0.0);
        assertNull(rec.get("samplesUnmapped"));
    }

    /** Retired 67 (PSI) lands under its canonical 196's field, converted with 196's entry, as the scalar does. */
    @Test
    public void retired_id_samples_land_under_the_canonical_field() throws Exception {
        JsonNode rec = decodeUnits("m@old", dbl(67, -10, 30.0));
        JsonNode samples = rec.get("samples");
        assertEquals(Set.of("tire_pressure_fl"), fieldNames(samples));
        double v = samples.get("tire_pressure_fl").get(0).get("v").asDouble();
        assertEquals(VssUnitsOracle.old(196, 30.0), v, 1e-9);
        assertEquals(rec.get("tire_pressure_fl").asDouble(), v, 0.0);
        assertNull("67 is not unmapped", rec.get("samplesUnmapped"));
    }

    /**
     * Review t71 c1 S1: 67 (retired) and 196 (its canonical) at one car time both land under tire_pressure_fl. The
     * series keeps the scalar path's wireRank winner (196, the canonical) in either upload order, and the loser is not
     * counted as dropped. Mutant "no wire tie-break in addFullSamples" keeps both samples and fails here.
     */
    @Test
    public void two_wire_ids_at_one_car_time_keep_the_scalar_winner_not_dropped() throws Exception {
        // An old manifest decoding both DBC signals under their own names (else the scalar path's per-name pick
        // decides before the wire tie-break does).
        Map<Integer, String> decoder = new HashMap<>(UNITS_DECODER);
        decoder.put(67, "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.PressureOld");
        assertEquals("196 is its own preferred wire ID", 196, FWTelemetryProcessor.preferredWireId(196));
        for (boolean retiredFirst : new boolean[]{true, false}) {
            JsonNode rec = retiredFirst
                    ? decodeUnits(new UnitsDdb(decoder), "m@old", dbl(67, -10, 30.0), dbl(196, -10, 40.0),
                            dbl(67, -20, 31.0))
                    : decodeUnits(new UnitsDdb(decoder), "m@old", dbl(196, -10, 40.0), dbl(67, -10, 30.0),
                            dbl(67, -20, 31.0));
            JsonNode fl = rec.get("samples").get("tire_pressure_fl");
            assertEquals("order " + retiredFirst, 2, fl.size());
            assertSample(fl.get(0), EVENT_MS - 20, VssUnitsOracle.old(196, 31.0));
            assertEquals(VssUnitsOracle.old(196, 40.0), fl.get(1).get("v").asDouble(), 1e-9);
            assertEquals("the scalar's winner", rec.get("tire_pressure_fl").asDouble(),
                    fl.get(1).get("v").asDouble(), 0.0);
            assertNull("the loser is not a dropped sample", rec.get("samplesDropped"));
        }
    }

    /** UNKNOWN units (failed decoder read): a converted ID (267) is dropped from samples, the rest kept as sent. */
    @Test
    public void unknown_units_id_is_dropped_from_samples() throws Exception {
        JsonNode rec = decodeUnits("f@flaky", dbl(267, -20, 50.0), dbl(56, -10, 2000.0));
        JsonNode samples = rec.get("samples");
        assertEquals(Set.of("rpm"), fieldNames(samples));
        assertSample(samples.get("rpm").get(0), EVENT_MS - 10, 2000.0);
        assertFalse(rec.has("battery_power"));
        assertNull("dropped before samples, not unmapped", rec.get("samplesUnmapped"));
    }

    @Test
    public void total_bounds_keep_a_record_under_half_the_kafka_limit() {
        assertTrue(FWTelemetryProcessor.FULL_SAMPLE_BYTE_BUDGET <= 256 * 1024);
        assertTrue(FWTelemetryProcessor.FULL_SAMPLE_TOTAL_CAP > FWTelemetryProcessor.FULL_SAMPLE_CAP_PER_SIGNAL);
    }

    @Test
    public void cap_is_the_largest_max_sample_count_a_campaign_may_request() {
        assertEquals(AgentFeatures.DEFAULT_SAMPLE_BUFFER_CAP, FWTelemetryProcessor.FULL_SAMPLE_CAP_PER_SIGNAL);
    }

    @Test
    public void critical_prefix_is_a_routed_prefix() {
        assertEquals("cms-critical-", FWTelemetryProcessor.CRITICAL_CAMPAIGN_PREFIX);
        assertTrue(TelemetryDataProcessor.ROUTED_CAMPAIGN_PREFIXES.contains(FWTelemetryProcessor.CRITICAL_CAMPAIGN_PREFIX));
    }

    @Test
    public void critical_upload_with_no_samples_has_no_samples_key() throws Exception {
        List<String> recs = decode(env("VINKNOWN", 4000,
                b64(snappy(vd("cms-critical-tire_blowout@h1", "dm@h1").build().toByteArray()))));
        assertEquals(1, recs.size());
        assertFalse(recs.get(0).contains("\"samples\""));
    }

    // ── Serialization ─────────────────────────────────────────────────────────

    @Test
    public void critical_record_serializes_to_stable_json_and_stays_routed() throws Exception {
        String raw = decodeWith(multiSampleUpload("cms-critical-tire_blowout@h1", "VINKNOWN", 2000), withCmsFields()).get(0);
        JsonNode rec = MAPPER.readTree(raw);
        // Round trip is byte-identical: no duplicate keys, no non-JSON numbers.
        assertEquals(raw, MAPPER.writeValueAsString(rec));
        // samples follows signalTimes and the counts; campaignSyncId stays ahead of nested objects (classify reads the first one).
        List<String> keys = new ArrayList<>(fieldNamesOrdered(rec));
        assertEquals("samples is the last key", "samples", keys.get(keys.size() - 1));
        assertTrue(keys.indexOf("samplesUnmapped") < keys.indexOf("samples"));
        assertTrue(keys.indexOf("campaignSyncId") < keys.indexOf("signals"));
        assertEquals(Set.of("speed", "lat"), fieldNames(rec.get("samples")));
        for (Iterator<Map.Entry<String, JsonNode>> it = rec.get("samples").fields(); it.hasNext(); ) {
            Map.Entry<String, JsonNode> e = it.next();
            assertTrue(e.getKey(), e.getValue().isArray());
            for (JsonNode s : e.getValue()) {
                assertEquals(Set.of("t", "v"), fieldNames(s));
                assertTrue(s.get("t").isIntegralNumber());
                assertTrue(s.get("v").isNumber() || s.get("v").isTextual());
            }
        }
        TelemetryDataProcessor.Verdict v = TelemetryDataProcessor.classify(raw);
        assertEquals(TelemetryDataProcessor.Outcome.DROP_ROUTED_CAMPAIGN, v.outcome);
        assertEquals("cms-critical-tire_blowout", v.campaignSyncId);
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    /** Decode with the standard fake: no catalog mapping, so a critical record's inputs are all unmapped. */
    private static List<String> decode(String input) {
        return decodeWith(input, standard());
    }

    private static List<String> decodeWith(String input, FakeGoldenDdb fake) {
        FWTelemetryProcessor.setDdbForTest(fake);
        return FWTelemetryProcessor.decodeFWTelemetry(input, VEHICLES_TABLE, DECODER_TABLE, REGION);
    }

    /**
     * The standard fake plus {@code doubles} signals (IDs {@link #S_BASE}.., Vehicle.Test.S&lt;k&gt; → s&lt;k&gt;) and
     * {@code strings} signals (IDs 200.., Vehicle.Test.Text&lt;k&gt; → text&lt;k&gt;), all in the catalog
     * with Speed and Latitude.
     */
    private static FakeGoldenDdb manySignals(int doubles, int strings) {
        List<Map<String, AttributeValue>> catalog = new ArrayList<>();
        FakeGoldenDdb fake = new FakeGoldenDdb(false) {
            @Override
            public ScanResponse scan(ScanRequest req) {
                if (req.tableName() != null && req.tableName().contains("signal-catalog"))
                    return ScanResponse.builder().items(catalog).build();
                return super.scan(req);
            }
        };
        FakeGoldenDdb std = standard();
        fake.queryData.putAll(std.queryData);
        fake.knownVins.putAll(std.knownVins);
        catalog.add(catalogRow(1, "Vehicle.Speed", "speed"));
        catalog.add(catalogRow(9008, "Vehicle.CurrentLocation.Latitude", "lat"));
        for (int k = 0; k < doubles; k++) {
            fake.addSignal("DECODER#dm@h1#1", S_BASE + k, "Vehicle.Test.S" + k);
            catalog.add(catalogRow(S_BASE + k, "Vehicle.Test.S" + k, "s" + k));
        }
        for (int k = 0; k < strings; k++) {
            fake.addSignal("DECODER#dm@h1#1", 200 + k, "Vehicle.Test.Text" + k);
            catalog.add(catalogRow(200 + k, "Vehicle.Test.Text" + k, "text" + k));
        }
        return fake;
    }

    /**
     * A catalog row with its numeric {@code signal_id}: on VSS 6.1 the loader names by ID and leaves out a row with
     * no usable {@code signal_id} ({@code SignalCatalogLoader}, spec 2026-12-07-vss-6-1-signal-alignment D10).
     */
    private static Map<String, AttributeValue> catalogRow(int signalId, String vssPath, String jsonField) {
        return Map.of("signal_id", AttributeValue.builder().n(String.valueOf(signalId)).build(),
                "vss_path", AttributeValue.builder().s(vssPath).build(),
                "json_field", AttributeValue.builder().s(jsonField).build());
    }

    /** The standard fake plus decoder signals and catalog rows given as {id, vss_path, json_field}. */
    private static FakeGoldenDdb withCatalog(String[]... rows) {
        List<Map<String, AttributeValue>> catalog = new ArrayList<>();
        FakeGoldenDdb fake = new FakeGoldenDdb(false) {
            @Override
            public ScanResponse scan(ScanRequest req) {
                if (req.tableName() != null && req.tableName().contains("signal-catalog"))
                    return ScanResponse.builder().items(catalog).build();
                return super.scan(req);
            }
        };
        FakeGoldenDdb std = standard();
        fake.queryData.putAll(std.queryData);
        fake.knownVins.putAll(std.knownVins);
        for (String[] r : rows) {
            fake.addSignal("DECODER#dm@h1#1", Integer.parseInt(r[0]), r[1]);
            catalog.add(catalogRow(Integer.parseInt(r[0]), r[1], r[2]));
        }
        return fake;
    }

    /** A double sample item as the processor writes it. */
    private static ObjectNode item(long t, double v) {
        ObjectNode n = MAPPER.createObjectNode();
        n.put("t", t);
        n.put("v", v);
        return n;
    }

    /** Decoder IDs for the units tests: 66 Speed (mph → km/h), 67 retired → 196 (PSI → kPa), 267 (kW → W), 56 (none). */
    private static final Map<Integer, String> UNITS_DECODER = Map.of(
            66, "Vehicle.Speed", 67, "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure",
            196, "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure",
            267, "Vehicle.Powertrain.TractionBattery.CurrentPower", 56, "Vehicle.Powertrain.CombustionEngine.Speed");

    /** After D7 step 3: no primary row for 67, so it emits 196's field. */
    private static final List<Map<String, AttributeValue>> UNITS_CATALOG = List.of(
            catalogRow(66, "Vehicle.Speed", "speed"),
            catalogRow(196, "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure", "tire_pressure_fl"),
            catalogRow(267, "Vehicle.Powertrain.TractionBattery.CurrentPower", "battery_power"),
            catalogRow(56, "Vehicle.Powertrain.CombustionEngine.Speed", "rpm"));

    /** Snapshot "m@old" (MANIFEST without {@code vssUnits}); a read of "f@flaky" throws (UNKNOWN units). */
    private static final class UnitsDdb extends FWTelemetryProcessorIdKeyingTest.IdKeyingTestDdb {
        UnitsDdb() {
            this(UNITS_DECODER);
        }

        UnitsDdb(Map<Integer, String> decoder) {
            super(decoder, UNITS_CATALOG, false);
            addSignals("DECODER#m@old#1", decoder);
        }

        @Override
        public QueryResponse query(QueryRequest req) {
            Map<String, AttributeValue> v = req.expressionAttributeValues();
            String pk = v != null && v.containsKey(":pk") ? v.get(":pk").s() : "";
            if (pk.equals("DECODER#f@flaky#1")) throw new RuntimeException("simulated throttle");
            QueryResponse r = super.query(req);
            if (!pk.equals("DECODER#m@old#1") || r.items().isEmpty()) return r;
            List<Map<String, AttributeValue>> items = new ArrayList<>(r.items());
            items.add(Map.of("pk", AttributeValue.fromS(pk), "sk", AttributeValue.fromS("MANIFEST")));
            return r.toBuilder().items(items).build();
        }
    }

    /** A {@code cms-critical-*} upload decoded against {@link UnitsDdb} under decoder sync ID {@code syncId}. */
    private static JsonNode decodeUnits(String syncId, CapturedSignal... sigs) throws Exception {
        return decodeUnits(new UnitsDdb(), syncId, sigs);
    }

    private static JsonNode decodeUnits(UnitsDdb ddb, String syncId, CapturedSignal... sigs) throws Exception {
        VehicleData.Builder b = vd("cms-critical-tire_blowout@h1", syncId);
        for (CapturedSignal s : sigs) b.addCapturedSignals(s);
        FWTelemetryProcessor.setDdbForTest(ddb);
        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(
                env("VIN_UNITS", 5000, b64(snappy(b.build().toByteArray()))), VEHICLES_TABLE, DECODER_TABLE, REGION);
        assertFalse("must emit a record", recs.isEmpty());
        return MAPPER.readTree(recs.get(0));
    }

    /** Serialized length, measured by Jackson (not by the processor's arithmetic). */
    private static int len(JsonNode n) throws Exception {
        return MAPPER.writeValueAsBytes(n).length;
    }

    /**
     * First synthetic double-signal ID. Was 100: samples now come from the toVssUnits list (VSS p243 c1 W1), and
     * 103 (retired), 108, 115, 117 (conversions-6.1.json) are real 6.1 IDs, so 3000.. keeps them synthetic.
     */
    private static final int S_BASE = 3000;

    /** Budget for the exact-byte tests, small enough for double samples to reach it under the count caps. */
    private static final int TEST_BUDGET = 4096;

    /** Loads CMS_FIELDS with Vehicle.Test.S&lt;k&gt; → s&lt;k&gt; for k &lt; doubles, for direct addFullSamples calls. */
    private static void loadFields(int doubles) throws Exception {
        decodeWith(env("VINKNOWN", 5000, b64(snappy(vd("camp@h1", "dm@h1")
                .addCapturedSignals(dbl(1, -1, 1)).build().toByteArray()))), manySignals(doubles, 0));
    }

    /** A double sample of Vehicle.Test.S&lt;k&gt; (json_field s&lt;k&gt;) at car time t. */
    private static Sample dsample(int k, long t, double v) {
        return new Sample("VEH-KNOWN", "Vehicle.Test.S" + k, S_BASE + k, t, v, "dm@h1", "cms-critical-x@h1", false);
    }

    /** {@code v} values whose JSON form is 3 + extra characters (0 ≤ extra ≤ 11): 1.0, 0.11, 0.111, ... */
    private static double widened(int extra) {
        return extra == 0 ? 1.0 : Double.parseDouble("0.1" + "1".repeat(extra));
    }

    /**
     * {@code {field: [...]}} of the newest double samples (t = EVENT_MS - n .. EVENT_MS - 1, car-time order) that
     * serializes to exactly {@code target} bytes: as many {@code v = 1.0} items as fit, the oldest ones' values
     * widened by the remainder.
     */
    private static ObjectNode keptSeries(String field, int target) throws Exception {
        ObjectNode one = MAPPER.createObjectNode();
        one.putArray(field).add(item(EVENT_MS - 1, 1.0));
        int itemLen = len(item(EVENT_MS - 1, 1.0));
        int n = 1 + (target - len(one)) / (itemLen + 1);
        ObjectNode out = MAPPER.createObjectNode();
        ArrayNode arr = out.putArray(field);
        for (int i = n; i >= 1; i--) arr.add(item(EVENT_MS - i, 1.0));
        int delta = target - len(out);
        assertTrue("remainder " + delta, delta >= 0 && delta <= itemLen);
        for (int i = 0; delta > 0; i++) {
            int extra = Math.min(11, delta);
            arr.set(i, item(EVENT_MS - (n - i), widened(extra)));
            delta -= extra;
        }
        assertEquals("constructed to the byte", target, len(out));
        return out;
    }

    /** Kept samples fit the budget, and adding the next-oldest dropped item to them would not. */
    private static void assertAtBudgetBoundary(JsonNode samples, String nextField, ObjectNode nextItem, int budget)
            throws Exception {
        assertTrue(len(samples) + " <= budget", len(samples) <= budget);
        ObjectNode plus = samples.deepCopy();
        ArrayNode arr = plus.has(nextField) ? (ArrayNode) plus.get(nextField) : plus.putArray(nextField);
        arr.insert(0, nextItem);
        assertTrue(len(plus) + " > budget with the next-oldest dropped item", len(plus) > budget);
    }

    /** Buffer > 1 on Speed (out of car-time order), plus Latitude and a string trigger signal. */
    private static String multiSampleUpload(String campaign, String vin, long ts) throws Exception {
        VehicleData.Builder b = vd(campaign, "dm@h1")
                .addCapturedSignals(dbl(1, -200, 1))
                .addCapturedSignals(dbl(1, -100, 2))
                .addCapturedSignals(dbl(1, -300, 3))
                .addCapturedSignals(dbl(9008, -50, 30.1))
                .addCapturedSignals(str(5, -10, "go"));
        return env(vin, ts, b64(snappy(b.build().toByteArray())));
    }

    private static void assertSample(JsonNode s, long t, double v) {
        assertEquals(t, s.get("t").asLong());
        assertEquals(v, s.get("v").asDouble(), 0.0);
    }

    private static Set<String> fieldNames(JsonNode n) {
        return new HashSet<>(fieldNamesOrdered(n));
    }

    private static List<String> fieldNamesOrdered(JsonNode n) {
        List<String> out = new ArrayList<>();
        n.fieldNames().forEachRemaining(out::add);
        return out;
    }
}
