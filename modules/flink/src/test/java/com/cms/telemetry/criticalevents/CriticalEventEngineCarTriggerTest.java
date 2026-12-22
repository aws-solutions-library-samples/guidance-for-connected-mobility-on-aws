// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.After;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.junit.runners.Parameterized;

import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collection;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import static org.junit.Assert.*;

/**
 * T7.1b1: the engine's re-check of car triggers (spec D6 "Re-check", S14; re-check model decision 152). Rows are the
 * fixture's ({@code stage2-rules.vss.json}); every test runs on the heap and the RocksDB backend.
 *
 * <p>{@link #tireUpload} ports one case of {@code deployment/scripts/tests/test_car_trigger_confirmable.py}
 * ({@code tire_blowout}, onset 20 000 ms, jitter 0, car phase 0, window close on the next reading): frames at the DBC
 * cycles (196/199/202/205 1000 ms, 1401 100 ms) offset 30 + 7k ms, FL pressure 240 → 0 kPa and 1401 0.2 → 2.0 g at
 * the onset, the car condition firing at 24 030 ms, and the upload holding the compiled buffers (10 samples per
 * pressure, 91 of 1401). The cloud rule is TRUE only at the 1401 sample of 22 058 ms: after the last sample both closed
 * 196 windows read 0 kPa, so the drop is gone.
 *
 * <p>Mutants (applied in place, each caught): (a) an unconfirmed trigger notified ({@code recordUnconfirmedTrigger}
 * replaced by an open of the first term) → {@link #unconfirmedTrigger_counted_notNotified}; (b) S14 bound removed
 * ({@code list.size() > bound} never true) → {@link #forgedBurst_boundedPerInput}; (c) evaluation once after the last
 * sample instead of after each → {@link #confirmedTrigger_notifiesOnce_withCarEvidence} and the other tire tests.
 *
 * <p>T7.1b2 (overlapping uploads, history item; mutants applied in place, each caught): (e) the overlap skip removed
 * → {@link #overlappingConfirmedUploads_alreadyAppliedSamplesSkipped}; (f) the history write removed →
 * {@link #unconfirmedTrigger_counted_notNotified} and three others. The T7.1b2 car-time rate limit is gone (security
 * t71 c1 W1/W2); its tests ({@code secondTriggerInsideFloor_rateLimited_skipped},
 * {@code secondTriggerJustBelowFloor_withinTolerance_reChecked}, {@code secondTriggerTwoSecondsBelowFloor_rateLimited},
 * {@code rateLimit_toleranceIsOneSecondOrHalfTheFloor}) are replaced by the gate and throttle tests below.
 *
 * <p>Security t71 c1 (mutants applied in place, each caught): (h) the stale gate removed →
 * {@link #backdatedTriggersAtOneInstant_atMostOneHistoryWrite}; (i) the overlap armed by unconfirmed triggers →
 * {@link #forgedUnconfirmedTrigger_doesNotBlockRealTrigger}; (j) the history-write throttle removed →
 * {@link #backdatedTriggersAtOneInstant_atMostOneHistoryWrite}.
 *
 * <p>Review t71 c2 W1 (mutant applied in place, caught): (g) the record's in-order flag passed through to
 * {@code confirmCarTrigger} and {@code || !inOrder} restored on the promote check only (the open path untouched) →
 * {@link #staleCloudEpisode_outOfOrderCarTrigger_promotedOnce}.
 */
@RunWith(Parameterized.class)
public class CriticalEventEngineCarTriggerTest {

    @Parameterized.Parameters(name = "{0}")
    public static Collection<Object[]> backends() {
        return Arrays.asList(new Object[][] {{"heap"}, {"rocksdb"}});
    }

    private final boolean rocks;

    public CriticalEventEngineCarTriggerTest(String backend) {
        this.rocks = backend.equals("rocksdb");
    }

    private static final ObjectMapper MAPPER = new ObjectMapper();
    private static final String TIRE = "critical_event.tire_blowout";
    private static final String CRASH = "critical_event.crash_stopped";
    private static final String V = "V-CAR-TRIGGER";
    /** Epoch-aligned to every cloud window of the rows (2 s, 10 s). */
    private static final long B = 1_700_000_000_000L;
    private static final long TRIGGER_AT = B + 24_030L;
    private static final String TIRE_SYNC_ID = "cms-critical-tire_blowout@0123456789ab";
    private static final String[] TIRE_FIELDS = {"tire_pressure_fl", "tire_pressure_fr", "tire_pressure_rl",
            "tire_pressure_rr"};

    private static int seq = 0;
    private final List<EngineHarness> open = new ArrayList<>();

    @After
    public void closeAll() throws Exception {
        for (EngineHarness e : open) e.close();
    }

    // ── fixture ───────────────────────────────────────────────────────────────

    static SignalCatalog catalog() {
        List<SignalCatalog.Entry> e = new ArrayList<>();
        e.add(new SignalCatalog.Entry(196, "tire_pressure_fl", List.of("tirePressureFl"), "kPa", null, null));
        e.add(new SignalCatalog.Entry(199, "tire_pressure_fr", List.of(), "kPa", null, null));
        e.add(new SignalCatalog.Entry(202, "tire_pressure_rl", List.of(), "kPa", null, null));
        e.add(new SignalCatalog.Entry(205, "tire_pressure_rr", List.of(), "kPa", null, null));
        e.add(new SignalCatalog.Entry(1401, "wheel_vibration", List.of(), "g", null, null));
        e.add(new SignalCatalog.Entry(66, "speed", List.of(), "km/h", null, null));
        e.add(new SignalCatalog.Entry(1407, "crash_detected", List.of(), "bool", null, null));
        e.add(new SignalCatalog.Entry(56, "engine_rpm", List.of(), "rpm", null, null));
        e.add(new SignalCatalog.Entry(60, "ignition", List.of(), "bool", null, null));
        e.add(new SignalCatalog.Entry(45, "battery_voltage", List.of(), "V", null, null));
        return SignalCatalog.of(e);
    }

    static List<JsonNode> fixtureRows(String... ids) throws Exception {
        List<String> want = Arrays.asList(ids);
        List<JsonNode> out = new ArrayList<>();
        try (InputStream in = CriticalEventEngineCarTriggerTest.class.getResourceAsStream(
                "/critical-events/rules/stage2-rules.vss.json")) {
            assertNotNull(in);
            for (JsonNode n : MAPPER.readTree(in)) {
                if (want.contains(n.path("event_id").asText())) out.add(n.deepCopy());
            }
        }
        assertEquals(ids.length, out.size());
        for (JsonNode r : out) assertTrue("fixture row has car_form", r.has("car_form"));
        return out;
    }

    private EngineHarness start(String... ids) throws Exception {
        List<EventRule> rules = EngineHarness.rules(fixtureRows(ids), catalog());
        String id = "car-trigger-" + (seq++);
        EngineHarness e = rocks ? EngineHarness.startWithRocksDb(id, rules, catalog())
                : EngineHarness.start(id, rules, catalog());
        open.add(e);
        return e;
    }

    /** {field → [[t, v], ...]}, built in the order given. */
    static final class Upload {
        final Map<String, List<double[]>> samples = new LinkedHashMap<>();

        Upload add(String field, long t, double v) {
            samples.computeIfAbsent(field, k -> new ArrayList<>()).add(new double[]{t, v});
            return this;
        }
    }

    /** The ported mirror case (class doc); {@code vibration} false gives the sensor-fault variant (1401 smooth). */
    static Upload tireUpload(boolean vibration) {
        return tireUpload(vibration, 0L);
    }

    /** {@link #tireUpload(boolean)} with every car time (and the onset) {@code shift} ms later. */
    static Upload tireUpload(boolean vibration, long shift) {
        Upload u = new Upload();
        for (int k = 0; k < 4; k++) {
            for (int i = 15; i <= 24; i++) {
                long t = B + shift + 30 + 7L * k + 1000L * i;
                u.add(TIRE_FIELDS[k], t, k == 0 && t >= B + shift + 20_000 ? 0.0 : 240.0);
            }
        }
        for (int j = 149; j <= 239; j++) {
            long t = B + shift + 58 + 100L * j;
            u.add("wheel_vibration", t, vibration && t >= B + shift + 20_000 ? 2.0 : 0.2);
        }
        return u;
    }

    /** An FW record of a car trigger: each field's newest sample as its scalar, plus {@code samples}. */
    static Records triggerRecord(String syncId, long receiveMs, Upload u) {
        return triggerRecord(V, syncId, receiveMs, u);
    }

    /** {@link #triggerRecord(String, long, Upload)} for car {@code vehicleId}. */
    static Records triggerRecord(String vehicleId, String syncId, long receiveMs, Upload u) {
        Records r = Records.fw(vehicleId, receiveMs);
        ObjectNode samples = r.node().putObject("samples");
        for (Map.Entry<String, List<double[]>> e : u.samples.entrySet()) {
            ArrayNode arr = samples.putArray(e.getKey());
            double[] newest = null;
            for (double[] s : e.getValue()) {
                ObjectNode item = arr.addObject();
                item.put("t", (long) s[0]);
                item.put("v", s[1]);
                if (newest == null || s[0] >= newest[0]) newest = s;
            }
            if (newest != null && !e.getKey().equals("tirePressureFl")) r.put(e.getKey(), newest[1], (long) newest[0]);
        }
        r.node().put("campaignSyncId", syncId);
        return r;
    }

    private static Map<String, Object> attrs(EngineHarness e, String eventId) {
        return e.store.episodes(V, eventId).get(0).opened.attributes;
    }

    // ── tests ─────────────────────────────────────────────────────────────────

    @Test
    public void confirmedTrigger_notifiesOnce_withCarEvidence() throws Exception {
        EngineHarness e = start(TIRE);
        e.feed(triggerRecord(TIRE_SYNC_ID, TRIGGER_AT + 800, tireUpload(true)), TRIGGER_AT + 800);

        List<InMemoryEpisodeStore.Stored> eps = e.store.episodes(V, TIRE);
        assertEquals(1, eps.size());
        Episode ep = eps.get(0).opened;
        assertTrue(ep.notified);
        assertEquals(CriticalEventEngine.TRIGGER_CAR, ep.trigger);
        assertEquals("FL", ep.matchedLabel);
        assertEquals("tire:FL", ep.alertGroup);
        assertEquals("completing sample is 1401 at 22 058 ms", B + 22_058L, ep.openedAtCarMs);
        assertEquals("cms-critical-tire_blowout", ep.attributes.get("campaignSyncId"));
        assertTrue(((Number) ep.attributes.get("carTriggerSampleCount")).intValue() > 0);
        assertFalse(ep.evidence.isEmpty());
        assertEquals(0, e.engine.carTriggerNotConfirmed());
    }

    @Test
    public void unconfirmedTrigger_counted_notNotified() throws Exception {
        EngineHarness e = start(TIRE);
        e.feed(triggerRecord(TIRE_SYNC_ID, TRIGGER_AT + 800, tireUpload(false)), TRIGGER_AT + 800);
        assertEquals(0, e.store.notifiedCount(V, TIRE));
        assertTrue(e.store.episodes(V, TIRE).isEmpty());
        assertEquals(1, e.engine.carTriggerNotConfirmed());

        // D6: recorded as a history item, never notified.
        List<EpisodeStore.UnconfirmedCarTrigger> hist = e.store.unconfirmedCarTriggers();
        assertEquals(1, hist.size());
        EpisodeStore.UnconfirmedCarTrigger h = hist.get(0);
        assertEquals(V, h.vehicleId);
        assertEquals(TIRE, h.eventId);
        assertEquals("trigger car time: newest kept valid input sample (RR at 24 051 ms)", B + 24_051L, h.triggerCarMs);
        assertEquals("cms-critical-tire_blowout", h.campaignSyncId);
        assertEquals("every sample applied: 4 x 10 pressures + 91 of 1401", 131, h.sampleCount);
        assertEquals(CriticalEventEngine.CAR_TRIGGER_NOT_CONFIRMED_REASON, h.reason);
        assertEquals("one item per car and event", "CARTRIG#" + TIRE, EpisodeStore.unconfirmedCarTriggerKey(h.eventId));
        assertEquals(1L, h.countIncrement);
        assertEquals(0, e.engine.carTriggerHistoryWriteFailures());
    }

    @Test
    public void confirmedTrigger_writesNoHistoryItem() throws Exception {
        EngineHarness e = start(TIRE);
        e.feed(triggerRecord(TIRE_SYNC_ID, TRIGGER_AT + 800, tireUpload(true)), TRIGGER_AT + 800);
        assertEquals(1, e.store.notifiedCount(V, TIRE));
        assertTrue(e.store.unconfirmedCarTriggers().isEmpty());
    }

    @Test
    public void historyWriteFailure_counted_notRetried_recordNotBlocked() throws Exception {
        EngineHarness e = start(TIRE);
        e.store.failNext("putUnconfirmedCarTrigger", 1);
        e.feed(triggerRecord(TIRE_SYNC_ID, TRIGGER_AT + 800, tireUpload(false)), TRIGGER_AT + 800);
        assertEquals(1, e.engine.carTriggerNotConfirmed());
        assertEquals(1, e.engine.carTriggerHistoryWriteFailures());
        assertEquals("one call, no engine retry", 1, (int) e.store.calls.get("putUnconfirmedCarTrigger"));
        assertTrue(e.store.unconfirmedCarTriggers().isEmpty());

        // The car keeps going: a real blowout 10 s later (past the 9 s floor) confirms and notifies.
        long now = TRIGGER_AT + 10_800;
        e.feed(triggerRecord(TIRE_SYNC_ID, now, tireUpload(true, 10_000L)), now);
        assertEquals(1, e.store.notifiedCount(V, TIRE));
        assertEquals("no later retry of the failed write", 1, (int) e.store.calls.get("putUnconfirmedCarTrigger"));
    }

    @Test
    public void unconfirmedHistoryThrottle_isRowHistory() throws Exception {
        // The unconfirmed-trigger history write throttle per seed row: max(1000, history) (T7.1d: vibration and stall
        // car windows W, history 30 s and 9 s, P not counted). Until prompt 460 this equalled the compiled
        // minimumIntervalMs; P0 car campaigns now compile at 1000 ms (compile_critical_campaigns
        // P0_MAX_TRIGGER_INTERVAL_MS), so the throttle is the longer of the two.
        Map<String, Long> throttle = Map.of(
                TIRE, 9_000L,
                "critical_event.wheel_vibration_severe", 30_000L,
                "critical_event.engine_stalled_moving", 9_000L,
                CRASH, 1_000L);  // T7.5d removed the 2a car forms (charging, battery heating, motor: 45 000)
        for (EventRule rule : EngineHarness.rules(fixtureRows(throttle.keySet().toArray(new String[0])), catalog())) {
            assertEquals(rule.eventId, (long) throttle.get(rule.eventId), CriticalEventEngine.carTriggerMinIntervalMs(rule));
        }
    }

    /** Security t71 c1 W2: no limit skips a re-check. A real blowout 4 s after an unconfirmed trigger notifies. */
    @Test
    public void secondTriggerInsideFloor_reChecked_notifies() throws Exception {
        EngineHarness e = start(TIRE);
        e.feed(triggerRecord(TIRE_SYNC_ID, TRIGGER_AT + 800, tireUpload(false)), TRIGGER_AT + 800);
        assertEquals(1, e.engine.carTriggerNotConfirmed());
        long now = TRIGGER_AT + 4_800;
        e.feed(triggerRecord(TIRE_SYNC_ID, now, tireUpload(true, 4_000L)), now);
        assertEquals(1, e.store.notifiedCount(V, TIRE));
        assertEquals("the scalars still took the normal path (4 s apart: not S5 limited)", 0, e.engine.rateLimited());
    }

    /**
     * Security t71 c1 W1 (the reviewer's {@code secProbe_backdatedTriggers_bypassRateLimit}): 71 forged unconfirmed
     * triggers at one processing instant: the honest-looking one, 50 dated 10 s further back each, 20 at one car time
     * 1 h back. Those older than the 60 s cutoff are refused before the re-check; the rest are re-checked but write
     * one history item between them, the others throttled and added to the next write's count.
     */
    @Test
    public void backdatedTriggersAtOneInstant_atMostOneHistoryWrite() throws Exception {
        EngineHarness e = start(TIRE);
        long now = TRIGGER_AT + 800;
        e.feed(triggerRecord(TIRE_SYNC_ID, now, tireUpload(false)), now);
        for (int k = 1; k <= 50; k++) {
            e.feed(triggerRecord(TIRE_SYNC_ID, now, tireUpload(false, -10_000L * k)), now);
        }
        for (int k = 0; k < 20; k++) {
            e.feed(triggerRecord(TIRE_SYNC_ID, now, tireUpload(false, -3_600_000L)), now);
        }
        assertEquals("one history write", 1, (int) e.store.calls.getOrDefault("putUnconfirmedCarTrigger", 0));
        assertEquals(1, e.store.unconfirmedCarTriggers().size());
        // Record car time B + 24 051 - 10 s k: k 1..5 within the 60 s cutoff (re-checked, throttled), 6..50 stale.
        assertEquals(45 + 20, e.engine.carTriggerStale());
        assertEquals(6, e.engine.carTriggerNotConfirmed());
        assertEquals(5, e.engine.carTriggerHistoryThrottled());
        assertTrue(e.store.episodes(V, TIRE).isEmpty());

        // The next write, past the 9 s floor in processing time, carries the 5 throttled triggers.
        long later = now + 9_000;
        e.feed(triggerRecord(TIRE_SYNC_ID, later, tireUpload(false, 9_000L)), later);
        List<EpisodeStore.UnconfirmedCarTrigger> hist = e.store.unconfirmedCarTriggers();
        assertEquals(2, hist.size());
        assertEquals(6L, hist.get(1).countIncrement);
        assertEquals(B + 33_051L, hist.get(1).triggerCarMs);
    }

    /**
     * Security t71 c1 W1: a stale or far-future trigger is refused: no re-check, no write, no episode. T7.5b: the
     * gate reads the newest kept input sample, and future samples are dropped per sample first, so the future half
     * puts every input sample past the 5 s tolerance (a trigger only partly ahead is re-checked on the rest).
     */
    @Test
    public void staleOrFutureTrigger_refused_neverWrites() throws Exception {
        EngineHarness e = start(TIRE);
        long now = TRIGGER_AT + 800 + 61_000; // newest input sample B + 24 051: 61.7 s old
        e.feed(triggerRecord(TIRE_SYNC_ID, now, tireUpload(true)), now);
        long early = TRIGGER_AT + 800 - 16_000; // oldest input sample B + 15 030: 6.2 s ahead
        e.feed(triggerRecord(TIRE_SYNC_ID, early, tireUpload(true)), early);
        assertEquals(2, e.engine.carTriggerStale());
        assertEquals(0, e.engine.carTriggerNotConfirmed());
        assertEquals(0, (int) e.store.calls.getOrDefault("putUnconfirmedCarTrigger", 0));
        assertTrue(e.store.episodes(V, TIRE).isEmpty());
    }

    /**
     * Security t71 c2 S1 (T7.5b): the gate reads the newest kept input sample, not the record's {@code vehicleTime}.
     * An honest blowout upload whose record also carries one non-input field (battery voltage, 45) sampled 20 s ahead
     * of the clock still notifies. Mutant "gate back on {@code vehicleTime}" refuses it and fails here.
     */
    @Test
    public void nonInputSampleAhead_doesNotRefuseHonestTrigger() throws Exception {
        EngineHarness e = start(TIRE);
        long now = TRIGGER_AT + 800;
        Records r = triggerRecord(TIRE_SYNC_ID, now, tireUpload(true)).put("battery_voltage", 12.6, now + 20_000);
        ((ObjectNode) r.node().get("samples")).putArray("battery_voltage").addObject().put("t", now + 20_000).put("v", 12.6);
        e.feed(r, now);
        assertEquals(0, e.engine.carTriggerStale());
        assertEquals(1, e.store.notifiedCount(V, TIRE));
        assertEquals(CriticalEventEngine.TRIGGER_CAR, e.store.episodes(V, TIRE).get(0).opened.trigger);
    }

    /**
     * Security t71 c2 S1 (T7.5b): every input sample more than 60 s old, one fresh non-input field (battery voltage):
     * refused as stale on the input samples, nothing written (no episode, no history item).
     */
    @Test
    public void staleInputSamples_freshNonInput_refused_neverWrites() throws Exception {
        EngineHarness e = start(TIRE);
        long now = TRIGGER_AT + 800 + 61_000; // newest input sample B + 24 051: 61.7 s old
        e.feed(triggerRecord(TIRE_SYNC_ID, now, tireUpload(true)).put("battery_voltage", 12.6, now), now);
        assertEquals(1, e.engine.carTriggerStale());
        assertEquals(0, e.engine.carTriggerNotConfirmed());
        assertEquals(0, (int) e.store.calls.getOrDefault("putUnconfirmedCarTrigger", 0));
        assertTrue(e.store.episodes(V, TIRE).isEmpty());
    }

    /** T7.5b: a trigger that keeps no input sample (every one past the future tolerance) is refused as stale. */
    @Test
    public void noKeptInputSample_refusedAsStale() throws Exception {
        EngineHarness e = start(TIRE);
        long now = TRIGGER_AT + 800;
        // The whole upload 30 s ahead (oldest sample B + 45 030): every input sample is dropped as future.
        e.feed(triggerRecord(TIRE_SYNC_ID, now, tireUpload(true, 30_000L)), now);
        assertEquals(1, e.engine.carTriggerStale());
        assertEquals(0, e.engine.carTriggerNotConfirmed());
        assertEquals(0, (int) e.store.calls.getOrDefault("putUnconfirmedCarTrigger", 0));
        assertTrue(e.store.episodes(V, TIRE).isEmpty());
    }

    /**
     * Review t75 S3 / security t75 S2 (probe P2): the gate reads only samples that pass {@code isValid}. One fresh
     * out-of-range 1401 sample (999 g, valid_max 20) plus blowout samples about 120 s old: refused as stale, nothing
     * written, no episode. Mutant "gate before {@code isValid}" passes the gate; the re-check drops the 999 sample
     * and opens an un-notified episode on the stale match, and this test fails.
     */
    @Test
    public void freshInvalidInputSample_staleValidSamples_refusedAsStale() throws Exception {
        EngineHarness e = start(TIRE);
        long now = B + 24_051L + 120_000L; // newest valid input sample (RR) 120 s old
        Upload u = tireUpload(true).add("wheel_vibration", now, 999.0);
        e.feed(triggerRecord(TIRE_SYNC_ID, now, u), now);
        assertEquals(1, e.engine.carTriggerStale());
        assertEquals(0, e.engine.carTriggerNotConfirmed());
        assertEquals(0, (int) e.store.calls.getOrDefault("putUnconfirmedCarTrigger", 0));
        assertTrue(e.store.episodes(V, TIRE).isEmpty());
    }

    /**
     * Security t75 S1 (probe P1): a record whose {@code vehicleTime} is 10 years ahead, with fresh non-confirming
     * samples, writes its history item with the newest kept valid input sample's car time (bounded by the gate),
     * not the record's {@code vehicleTime}. Mutant "history stores {@code recordCarTime}" fails here.
     */
    @Test
    public void futureVehicleTime_historyTriggerCarTimeIsNewestValidSample() throws Exception {
        EngineHarness e = start(TIRE);
        long now = TRIGGER_AT + 800;
        Records r = triggerRecord(TIRE_SYNC_ID, now, tireUpload(false));
        r.node().put("vehicleTime", now + 10L * 365 * 24 * 3_600_000L);
        e.feed(r, now);
        assertEquals(0, e.engine.carTriggerStale());
        assertEquals(1, e.engine.carTriggerNotConfirmed());
        List<EpisodeStore.UnconfirmedCarTrigger> hist = e.store.unconfirmedCarTriggers();
        assertEquals(1, hist.size());
        assertEquals("newest valid input sample (RR at 24 051 ms)", B + 24_051L, hist.get(0).triggerCarMs);
        assertTrue(hist.get(0).triggerCarMs - now <= CriticalEventEngine.FUTURE_TOLERANCE_MS);
    }

    /**
     * Security t71 c1 W2 (the reviewer's {@code secProbe_forgedUnconfirmedBlocksRealTrigger}): a forged
     * non-confirming trigger dated 4 s ahead, then the real blowout 200 ms later. The forged one arms nothing.
     */
    @Test
    public void forgedUnconfirmedTrigger_doesNotBlockRealTrigger() throws Exception {
        EngineHarness e = start(TIRE);
        long now = TRIGGER_AT + 800;
        e.feed(triggerRecord(TIRE_SYNC_ID, now, tireUpload(false, 4_000L)), now);
        assertEquals(1, e.engine.carTriggerNotConfirmed());
        e.feed(triggerRecord(TIRE_SYNC_ID, now + 200, tireUpload(true, 0L)), now + 200);
        assertEquals(1, e.store.notifiedCount(V, TIRE));
        assertEquals(CriticalEventEngine.TRIGGER_CAR, e.store.episodes(V, TIRE).get(0).opened.trigger);
    }

    /**
     * Review t71 c1 W1: a feed record with a newer car time (B + 24 500) reaches the engine before the trigger record
     * (newest sample B + 24 051), so the record is out of order. The re-check runs on scratch windows, so the match
     * notifies on the completing sample's freshness alone. Mutant "inOrder restored for car triggers" (the record's
     * in-order flag passed to the open) leaves the episode un-notified and fails here.
     */
    @Test
    public void newerFeedRecordFirst_carTriggerStillNotifies() throws Exception {
        EngineHarness e = start(TIRE);
        long t = B + 24_500L;
        e.feed(Records.fw(V, t + 300).put("tire_pressure_fl", 240.0, t).put("tire_pressure_fr", 240.0, t)
                .put("tire_pressure_rl", 240.0, t).put("tire_pressure_rr", 240.0, t)
                .put("wheel_vibration", 0.2, t), t + 300);
        e.feed(triggerRecord(TIRE_SYNC_ID, TRIGGER_AT + 800, tireUpload(true)), TRIGGER_AT + 800);
        List<InMemoryEpisodeStore.Stored> eps = e.store.episodes(V, TIRE);
        assertEquals(1, eps.size());
        assertEquals(CriticalEventEngine.TRIGGER_CAR, eps.get(0).opened.trigger);
        assertTrue("notified although the record is out of order", eps.get(0).notified);
        assertEquals(1, e.store.notifiedCount(V, TIRE));
        assertEquals(0, e.engine.carTriggerNotConfirmed());
    }

    /**
     * Review t71 c2 W1 (the reviewer's {@code p5_promoteOutOfOrder}): the promote half of the c1 W1 fix. A stale cloud
     * match (receive time about 99 s after car time) opens an un-notified episode; a feed record with a newer car time
     * (B + 24 500) arrives; then a fresh car trigger (newest sample B + 24 051) arrives out of order and confirms. The
     * open episode is promoted and notified once. Mutant "inOrder restored in the promote branch only" fails here.
     */
    @Test
    public void staleCloudEpisode_outOfOrderCarTrigger_promotedOnce() throws Exception {
        EngineHarness e = start(TIRE);
        long base = B - 200_000L;
        for (int k = 10; k <= 22; k++) {
            long t = base + 500 + 1000L * k;
            boolean low = t >= base + 20_000;
            e.feed(Records.fw(V, B - 100_000 + k).put("tire_pressure_fl", low ? 0.0 : 240.0, t)
                    .put("tire_pressure_fr", 240.0, t).put("tire_pressure_rl", 240.0, t)
                    .put("tire_pressure_rr", 240.0, t).put("wheel_vibration", low ? 2.0 : 0.2, t), B - 100_000 + k);
        }
        assertEquals("stale cloud episode", 1, e.store.episodes(V, TIRE).size());
        assertEquals("stale: not notified", 0, e.store.notifiedCount(V, TIRE));
        long t = B + 24_500L;
        e.feed(Records.fw(V, t + 300).put("tire_pressure_fl", 240.0, t).put("tire_pressure_fr", 240.0, t)
                .put("tire_pressure_rl", 240.0, t).put("tire_pressure_rr", 240.0, t)
                .put("wheel_vibration", 0.2, t), t + 300);
        e.feed(triggerRecord(TIRE_SYNC_ID, TRIGGER_AT + 800, tireUpload(true)), TRIGGER_AT + 800);
        List<InMemoryEpisodeStore.Stored> eps = e.store.episodes(V, TIRE);
        assertEquals("promoted, not a second episode", 1, eps.size());
        assertTrue("promoted although the trigger is out of order", eps.get(0).notified);
        assertEquals(1, e.store.notifiedCount(V, TIRE));
        assertEquals(0, e.engine.carTriggerNotConfirmed());
    }

    @Test
    public void triggerInsideS5Second_notDropped_scalarsStillLimited() throws Exception {
        EngineHarness e = start(TIRE);
        // A feed record 500 ms before the trigger's car time (B + 24 051): the trigger record is inside S5's 1 s.
        long t = B + 23_551L;
        e.feed(Records.fw(V, t + 300).put("tire_pressure_fl", 0.0, t).put("tire_pressure_fr", 240.0, t)
                .put("tire_pressure_rl", 240.0, t).put("tire_pressure_rr", 240.0, t)
                .put("wheel_vibration", 2.0, t), t + 300);
        e.feed(triggerRecord(TIRE_SYNC_ID, TRIGGER_AT + 800, tireUpload(true)), TRIGGER_AT + 800);
        assertEquals("the record's scalars: S5 as today", 1, e.engine.rateLimited());
        assertEquals(1, e.store.notifiedCount(V, TIRE));
        assertEquals(CriticalEventEngine.TRIGGER_CAR, e.store.episodes(V, TIRE).get(0).opened.trigger);
        assertEquals(B + 22_058L, e.store.episodes(V, TIRE).get(0).opened.openedAtCarMs);
    }

    /** 60 s aligned (B is 20 s past a minute). */
    private static final long C = B + 40_000L;
    private static final String CHARGING = "critical_event.charging_system_failed";

    /**
     * charging_system_failed with the car_form it carried until T7.5d (brief p373 T7.5d removed it: its upload never
     * confirms within the compiler's post-trigger limit). Copied from the removed seed row; the engine's overlap
     * accounting below needs a row whose upload doesn't confirm, and this one is the real instance.
     */
    private EngineHarness startChargingWithFormerCarForm() throws Exception {
        List<JsonNode> rows = new ArrayList<>();
        try (InputStream in = CriticalEventEngineCarTriggerTest.class.getResourceAsStream(
                "/critical-events/rules/stage2-rules.vss.json")) {
            assertNotNull(in);
            for (JsonNode n : MAPPER.readTree(in)) if (CHARGING.equals(n.path("event_id").asText())) rows.add(n.deepCopy());
        }
        assertEquals(1, rows.size());
        assertFalse("car_form removed from the fixture (T7.5d)", rows.get(0).has("car_form"));
        ((ObjectNode) rows.get(0)).putObject("car_form").put("condition", "signal(45) < 12.0 AND signal(60) == 1");
        String id = "car-trigger-" + (seq++);
        List<EventRule> rules = EngineHarness.rules(rows, catalog());
        EngineHarness e = rocks ? EngineHarness.startWithRocksDb(id, rules, catalog())
                : EngineHarness.start(id, rules, catalog());
        open.add(e);
        return e;
    }

    /** charging_system_failed's inputs at 1 s from {@code from} to {@code to} (45 +30, 60 +37, 66 +44 ms). */
    private static Upload chargingUpload(long from, long to) {
        Upload u = new Upload();
        for (long s = from; s <= to; s += 1000) {
            long tv = C + s + 30;
            double volts = tv < C + 200_000 ? 12.6 : tv < C + 201_000 ? 11.9 : 11.0;
            u.add("battery_voltage", tv, volts);
            u.add("ignition", C + s + 37, 1.0);
            u.add("speed", C + s + 44, 50.0);
        }
        return u;
    }

    /** Security t71 c1 W2: an unconfirmed upload arms no overlap, so the next upload counts all its samples. */
    @Test
    public void overlappingUploads_unconfirmedFirst_allSamplesCounted() throws Exception {
        EngineHarness e = startChargingWithFormerCarForm();
        String sync = "cms-critical-charging_system_failed@0123456789ab";
        // Upload 1 (180 s history, 45 s P0 floor): the dip starts at its last sample, no window closed low yet.
        long now1 = C + 201_000L;
        e.feed(triggerRecord(sync, now1, chargingUpload(21_000L, 200_000L)), now1);
        assertEquals(1, e.engine.carTriggerNotConfirmed());
        assertEquals(540, e.store.unconfirmedCarTriggers().get(0).sampleCount);

        // Upload 2, 45 s later: 180 s back, so its samples up to 200 044 ms were applied by upload 1.
        long now2 = C + 246_000L;
        e.feed(triggerRecord(sync, now2, chargingUpload(66_000L, 245_000L)), now2);
        List<InMemoryEpisodeStore.Stored> eps = e.store.episodes(V, CHARGING);
        assertEquals(1, eps.size());
        Episode ep = eps.get(0).opened;
        assertEquals(CriticalEventEngine.TRIGGER_CAR, ep.trigger);
        assertEquals("the low window closes on the 45 sample at 240 030 ms", C + 240_030L, ep.openedAtCarMs);
        assertTrue("in order: the overlap is older than the car's newest, the record is not", ep.notified);
        // Every sample up to the match: 45 at 66 030..240 030 (175), 60 and 66 at 66 0xx..239 0xx (174 each).
        assertEquals(523, ((Number) ep.attributes.get("carTriggerSampleCount")).intValue());
    }

    /**
     * Two overlapping uploads: the first confirms (notified); the second, 5 s later (sensor-fault shape, unconfirmed),
     * carries samples up to B + 22 058 (the first's completing sample, the newest it applied before the match). Those
     * are not evaluated or counted: the history item counts the 97 newer samples only (131 without the overlap skip).
     */
    @Test
    public void overlappingConfirmedUploads_alreadyAppliedSamplesSkipped() throws Exception {
        EngineHarness e = start(TIRE);
        e.feed(triggerRecord(TIRE_SYNC_ID, TRIGGER_AT + 800, tireUpload(true)), TRIGGER_AT + 800);
        assertEquals(1, e.store.notifiedCount(V, TIRE));
        long now = TRIGGER_AT + 5_800;
        e.feed(triggerRecord(TIRE_SYNC_ID, now, tireUpload(false, 5_000L)), now);
        assertEquals(1, e.store.episodes(V, TIRE).size());
        assertEquals(1, e.store.notifiedCount(V, TIRE));
        List<EpisodeStore.UnconfirmedCarTrigger> hist = e.store.unconfirmedCarTriggers();
        assertEquals(1, hist.size());
        // Pressures past B + 22 058: i 18..24 per wheel (7 x 4); 1401 at 5 058 + 100 j past it: j 171..239 (69).
        assertEquals(97, hist.get(0).sampleCount);
    }

    @Test
    public void carAndCloudMatch_oneMarker() throws Exception {
        EngineHarness e = start(TIRE);
        // The cloud path at 1 Hz: the drop closes at the 22 500 ms record.
        for (int k = 10; k <= 22; k++) {
            long t = B + 500 + 1000L * k;
            Records r = Records.fw(V, t + 300)
                    .put("tire_pressure_fl", t >= B + 20_000 ? 0.0 : 240.0, t)
                    .put("tire_pressure_fr", 240.0, t).put("tire_pressure_rl", 240.0, t)
                    .put("tire_pressure_rr", 240.0, t)
                    .put("wheel_vibration", t >= B + 20_000 ? 2.0 : 0.2, t);
            e.feed(r, t + 300);
        }
        assertEquals("cloud path matched", 1, e.store.notifiedCount(V, TIRE));
        assertEquals(Episode.TRIGGER_CLOUD, e.store.episodes(V, TIRE).get(0).opened.trigger);

        e.feed(triggerRecord(TIRE_SYNC_ID, TRIGGER_AT + 800, tireUpload(true)), TRIGGER_AT + 800);
        assertEquals(1, e.store.episodes(V, TIRE).size());
        assertEquals(1, e.store.notifiedCount(V, TIRE));
        assertEquals(0, e.engine.carTriggerNotConfirmed());
    }

    @Test
    public void forgedBurst_boundedPerInput() throws Exception {
        EngineHarness base = start(TIRE);
        base.feed(triggerRecord(TIRE_SYNC_ID, TRIGGER_AT + 800, tireUpload(true)), TRIGGER_AT + 800);
        int baseApplied = ((Number) attrs(base, TIRE).get("carTriggerSampleCount")).intValue();
        assertEquals(0, base.engine.carTriggerSamplesDropped());

        // 409 older 1401 samples before the 91 the campaign uploads: 500 > the bound of 91.
        Upload forged = new Upload();
        for (int j = -260; j < 149; j++) forged.add("wheel_vibration", B + 58 + 100L * j, 0.2);
        for (Map.Entry<String, List<double[]>> en : tireUpload(true).samples.entrySet()) {
            for (double[] s : en.getValue()) forged.add(en.getKey(), (long) s[0], s[1]);
        }
        assertEquals(500, forged.samples.get("wheel_vibration").size());
        EngineHarness e = start(TIRE);
        e.feed(triggerRecord(TIRE_SYNC_ID, TRIGGER_AT + 800, forged), TRIGGER_AT + 800);
        assertEquals(409, e.engine.carTriggerSamplesDropped());
        assertEquals("oldest dropped: same samples applied as the real upload", baseApplied,
                ((Number) attrs(e, TIRE).get("carTriggerSampleCount")).intValue());
        assertEquals(1, e.store.notifiedCount(V, TIRE));
    }

    @Test
    public void nanAndFutureSamples_dropped() throws Exception {
        EngineHarness e = start(TIRE);
        long now = TRIGGER_AT + 800;
        Records r = triggerRecord(TIRE_SYNC_ID, now, tireUpload(true));
        ArrayNode vib = (ArrayNode) r.node().get("samples").get("wheel_vibration");
        vib.insert(0, MAPPER.createObjectNode().put("t", B + 21_001L).put("v", "NaN"));
        vib.insert(0, MAPPER.createObjectNode().put("t", B + 21_002L).put("v", "Infinity"));
        // Past the 5 s future tolerance: dropped and counted.
        ArrayNode fl = (ArrayNode) r.node().get("samples").get("tire_pressure_fl");
        fl.add(MAPPER.createObjectNode().put("t", now + 5_001L).put("v", 0.0));
        e.feed(r, now);
        assertEquals(3, e.engine.carTriggerSamplesDropped());
        assertEquals(1, e.store.notifiedCount(V, TIRE));
        assertEquals(B + 22_058L, e.store.episodes(V, TIRE).get(0).opened.openedAtCarMs);
    }

    @Test
    public void samplesUnderEveryFieldKey_merged() throws Exception {
        EngineHarness e = start(TIRE);
        Upload u = tireUpload(true);
        // FL's post-drop samples arrive under the catalog's alternate key: merged by car time with the rest.
        List<double[]> fl = u.samples.get("tire_pressure_fl");
        List<double[]> moved = new ArrayList<>();
        for (double[] s : fl) if (s[1] == 0.0) moved.add(s);
        fl.removeAll(moved);
        for (double[] s : moved) u.add("tirePressureFl", (long) s[0], s[1]);
        e.feed(triggerRecord(TIRE_SYNC_ID, TRIGGER_AT + 800, u), TRIGGER_AT + 800);
        assertEquals(1, e.store.notifiedCount(V, TIRE));
        assertEquals(B + 22_058L, e.store.episodes(V, TIRE).get(0).opened.openedAtCarMs);
    }

    @Test
    public void sameTimeDuplicateInOneField_keptOnce() {
        Records r = Records.fw(V, B);
        ObjectNode s = r.node().putObject("samples");
        s.putArray("speed").add(MAPPER.createObjectNode().put("t", B).put("v", 1.0))
                .add(MAPPER.createObjectNode().put("t", B).put("v", 9.0))
                .add(MAPPER.createObjectNode().put("t", B + 100).put("v", 2.0));
        RecordReader.Samples got = RecordReader.readSamples(r.node(), catalog(), List.of(66), B, 5_000L);
        assertEquals(1, got.duplicates);
        assertEquals(2, got.bySignal.get(66).size());
        assertEquals(1.0, got.bySignal.get(66).get(0).value, 0.0);
    }

    @Test
    public void unknownCampaignName_ignored() throws Exception {
        EngineHarness e = start(TIRE);
        e.feed(triggerRecord("cms-critical-not_a_row@0123456789ab", TRIGGER_AT + 800, tireUpload(true)),
                TRIGGER_AT + 800);
        assertEquals(1, e.engine.carTriggerUnknownCampaign());
        assertEquals(0, e.engine.carTriggerNotConfirmed());
        assertTrue(e.store.episodes(V, TIRE).isEmpty());

        // Another campaign's record is not a car trigger at all, and no event is parsed out of other text.
        e.feed(triggerRecord("cms-safety-tire_blowout", TRIGGER_AT + 2_800, tireUpload(true)), TRIGGER_AT + 2_800);
        assertEquals(1, e.engine.carTriggerUnknownCampaign());
        assertTrue(e.store.episodes(V, TIRE).isEmpty());
    }

    @Test
    public void uploadOlderThanLiveWindow_stillConfirms() throws Exception {
        EngineHarness e = start(TIRE);
        // A 15 s feed record at 23 000 ms puts every live 2 s window's collecting start at 22 000 ms: applied to the
        // live windows, the upload's samples before it would be LATE_IGNORED.
        long t = B + 23_000L;
        e.feed(Records.fw(V, t + 300).put("tire_pressure_fl", 0.0, t).put("tire_pressure_fr", 240.0, t)
                .put("tire_pressure_rl", 240.0, t).put("tire_pressure_rr", 240.0, t)
                .put("wheel_vibration", 2.0, t), t + 300);
        e.feed(triggerRecord(TIRE_SYNC_ID, TRIGGER_AT + 800, tireUpload(true)), TRIGGER_AT + 800);
        assertEquals(1, e.store.notifiedCount(V, TIRE));
        assertEquals(CriticalEventEngine.TRIGGER_CAR, e.store.episodes(V, TIRE).get(0).opened.trigger);
    }

    @Test
    public void crashUpload_oneSamplePerInput_confirms() throws Exception {
        EngineHarness e = start(CRASH);
        long t = B + 30_000L;
        Upload u = new Upload().add("crash_detected", t, 1.0).add("speed", t - 40, 0.0);
        e.feed(triggerRecord("cms-critical-crash_stopped@0123456789ab", t + 900, u), t + 900);
        assertEquals(1, e.store.notifiedCount(V, CRASH));
        assertEquals(CriticalEventEngine.TRIGGER_CAR, e.store.episodes(V, CRASH).get(0).opened.trigger);
        assertEquals("both samples applied", 2, ((Number) attrs(e, CRASH).get("carTriggerSampleCount")).intValue());
    }

    // ── pins ──────────────────────────────────────────────────────────────────

    private static Path scripts() {
        Path p = Paths.get("").toAbsolutePath();
        while (p != null && !Files.isDirectory(p.resolve("deployment/scripts"))) p = p.getParent();
        assertNotNull("repo root above " + Paths.get("").toAbsolutePath(), p);
        return p.resolve("deployment/scripts");
    }

    @Test
    public void campaignName_matchesCompilerEventName() throws Exception {
        String src = new String(Files.readAllBytes(scripts().resolve("compile_critical_campaigns.py")),
                StandardCharsets.UTF_8);
        assertTrue(src.contains("NAME_PREFIX = \"" + CriticalEventEngine.CAR_CAMPAIGN_PREFIX + "\""));
        assertTrue(src.contains("EVENT_ID_PREFIX = \"" + CriticalEventEngine.EVENT_ID_PREFIX + "\""));
        assertTrue("compiler's name function", src.contains("def event_name(event_id: str) -> str:"));
        assertEquals("cms-critical-tire_blowout", CriticalEventEngine.carCampaignName(TIRE));
    }

    @Test
    public void floorInterval_isShortestCatalogCycle() throws Exception {
        JsonNode seed = MAPPER.readTree(scripts().resolve("signal_catalog_seed.json").toFile());
        long min = Long.MAX_VALUE;
        for (JsonNode row : seed.isArray() ? seed : seed.path("signals")) {
            JsonNode c = row.get("cycle_ms");
            if (c == null || c.isNull()) continue;
            long v = c.isNumber() ? c.asLong() : Long.parseLong(c.asText().isEmpty() ? "0" : c.asText());
            if (v > 0) min = Math.min(min, v);
        }
        assertEquals(CriticalEventEngine.CAR_TRIGGER_FLOOR_INTERVAL_MS, min);
    }

    /** Compiled figures from {@code test_car_trigger_confirmable.py::test_upload_sizes_are_the_compiled_ones}. */
    @Test
    public void bounds_atOrAboveCompiledMaxSampleCount() throws Exception {
        Map<String, Map<Integer, Integer>> compiled = Map.of(
                TIRE, Map.of(196, 10, 199, 10, 202, 10, 205, 10, 1401, 91),
                "critical_event.wheel_vibration_severe", Map.of(1401, 401, 66, 401),
                "critical_event.engine_stalled_moving", Map.of(56, 121, 66, 121, 60, 121),
                CRASH, Map.of(1407, 1, 66, 1));
        for (EventRule rule : EngineHarness.rules(fixtureRows(compiled.keySet().toArray(new String[0])), catalog())) {
            Map<Integer, Integer> got = CriticalEventEngine.carTriggerSampleBounds(rule);
            Map<Integer, Integer> want = compiled.get(rule.eventId);
            assertEquals(rule.eventId, want.keySet(), got.keySet());
            JsonNode overrides = rule.carForm.get("sample_interval_ms");
            for (Map.Entry<Integer, Integer> w : want.entrySet()) {
                int g = got.get(w.getKey());
                if (overrides != null && overrides.has(Integer.toString(w.getKey()))) {
                    assertTrue(rule.eventId + " " + w.getKey(), g >= w.getValue());
                } else {
                    assertEquals(rule.eventId + " " + w.getKey(), (int) w.getValue(), g);
                }
            }
        }
    }
}
