// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.cms.telemetry.criticalevents.geofence.FenceSource;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.junit.After;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import static org.junit.Assert.*;

/**
 * Geofencing T7.2 (spec 2026-12-12-geofencing D7, car trigger): a {@code cms-critical-vehicle_moved} upload's 60/66
 * samples feed {@code VehicleMovedEvaluator}, so one upload of 62 s can open the 60 s hold with {@code trigger: car};
 * every fail-closed path counts and opens nothing. Numbers and texts are literals.
 *
 * <p>Mutants (each caught; recorded in mutation-record-g7b.md):
 * <ul>
 *   <li>K1 the row's enabled check dropped in movedTriggerReadings → {@link #disabledRowCountsUnknownAndOpensNothing}
 *   <li>K2 the car_form check dropped → {@link #rowWithoutCarFormCountsUnknownAndFeedsNoSamples}
 *   <li>K3 the post-trigger range not checked (bound from any P) → {@link #postTriggerOutsideTheRangeIsRefused}
 *   <li>K4 the freshness gate removed → {@link #staleUploadIsRefused}
 *   <li>K5 the ignition-seen check removed → {@link #uploadWithoutIgnitionSamplesIsRefused}
 *   <li>K6 the per-input bound not applied → {@link #boundKeepsTheNewestSamples}
 *   <li>K7 the validity check removed → {@link #invalidSamplesAreSkipped}
 *   <li>K8 the evaluator's car-time guard removed → {@link #uploadDecidesItsOwnWindowAfterTheFeedStartedTheHold}
 *   <li>K21 the last-close skip removed from confirmUpload → {@link #lateUploadAfterTheCloudEpisodeClosedOpensNothing}
 *   <li>K22 the last close not recorded → {@link #lateUploadAfterTheCloudEpisodeClosedOpensNothing}
 *   <li>K25 closedElsewhere forced false (only the 24 h arm expires) → {@link #anOpenWhoseStoreWriteThrewIsRetriedByTheNextUpload}
 *   <li>(the expiry CLOSE not added to the actions is close to equivalent: by the time an upload can open past the
 *       24 h arm the store's sweep has closed the episode, so the CLOSE is a no-op; review g7b c4 W1)
 *   <li>K9 trigger left cloud on a sample-completed open → {@link #towUploadOpensWithTriggerCar}
 *   <li>K10 carTriggerRule's moved skip removed (also counted unknown there) → {@link #movedCampaignCountedOnceWithStageRules}
 *   <li>K11 NotConfirmed counted while an episode was already open → {@link #uploadAfterACloudOpenAddsNothing}
 *   <li>K12 same-time samples not merged (the speed at an ignition sample's time is lost) → {@link #sameTimeSamplesMakeOneReading}
 *   <li>K15 the upload's ignition-on reset removed → {@link #ignitionOnInsideTheUploadResetsItsHold}
 *   <li>K16 lastReadingCarMs not moved up on an upload open → VehicleMovedUploadTest (here the upload record's own
 *       reading moves it past the open by itself, so this engine-level mutant is close to equivalent)
 *   <li>(review g7b c1 C1) c1's design, the upload fed into the shared hold after the feed's readings, fails
 *       {@link #phaseSweepWithTheFeedRunning} (car wins 0 of 15 there)
 * </ul>
 */
public class CriticalEventEngineMovedCarTriggerTest {

    private static final ObjectMapper MAPPER = new ObjectMapper();
    private static final long T0 = 1_766_000_000_000L;
    private static final String V = "V1";
    private static final String MOVED = "critical_event.vehicle_moved";
    private static final String SYNC = "cms-critical-vehicle_moved@0123456789ab";
    private static final double LAT = 47.6242, LNG = -122.3321;

    private KeyedOneInputStreamOperatorTestHarness<String, String, String> h;
    private CriticalEventEngine engine;
    private InMemoryEpisodeStore store;
    private static int seq;

    @After
    public void close() throws Exception {
        if (h != null) h.close();
    }

    // ── fixtures ─────────────────────────────────────────────────────────────

    private static AttributeValue n(String v) { return AttributeValue.builder().n(v).build(); }

    private static SignalCatalog catalog() {
        List<SignalCatalog.Entry> e = new ArrayList<>();
        e.add(new SignalCatalog.Entry(60, "ignitionOn", List.of(), "bool", null, "Vehicle.CMS.Powertrain.IgnitionOn"));
        e.add(new SignalCatalog.Entry(66, "speed", List.of(), "km/h", null, "Vehicle.Speed"));
        return SignalCatalog.of(e);
    }

    /** The six geofence catalog rows; vehicle_moved enabled or not, with {@code carForm} (null = none). */
    private static List<Map<String, AttributeValue>> rows(boolean movedEnabled, Map<String, AttributeValue> carForm) {
        List<Map<String, AttributeValue>> rows = CriticalEventEngineFenceTest.catalogRows(true,
                movedEnabled ? null : MOVED);
        for (Map<String, AttributeValue> r : rows) {
            if (MOVED.equals(r.get("event_id").s()) && carForm != null) {
                r.put("car_form", AttributeValue.builder().m(carForm).build());
            }
        }
        return rows;
    }

    /** The seeded car form, post-trigger {@code post} (null = key absent). */
    private static Map<String, AttributeValue> carForm(String post) {
        Map<String, AttributeValue> m = new LinkedHashMap<>();
        m.put("condition", AttributeValue.builder().s("signal(60) == 0 AND signal(66) > 8.05").build());
        m.put("minimumIntervalMs", n("90000"));
        if (post != null) m.put("postTriggerCollectionDuration", n(post));
        return m;
    }

    private void start(List<Map<String, AttributeValue>> catalogRows) throws Exception {
        start(catalogRows, List.of());
    }

    private void start(List<Map<String, AttributeValue>> catalogRows, List<EventRule> rules) throws Exception {
        String id = "moved-car-" + (seq++);
        store = InMemoryEpisodeStore.register(id);
        FixedRuleSource.set(id, catalog(), rules);
        CriticalEventEngineFenceTest.SwitchScanner.ROWS.put(id, List.of());
        CriticalEventEngineFenceTest.SwitchScanner.RULES.put(id, catalogRows);
        CriticalEventEngineFenceTest.SwitchScanner.FAIL.put(id, false);
        CriticalEventEngineFenceTest.SwitchScanner.RULE_SCANS.put(id, 0);
        FenceSource fences = FenceSource.reloadingBounds("fences",
                new CriticalEventEngineFenceTest.SwitchScanner(id), "rules");
        engine = new CriticalEventEngine(FixedRuleSource.ref(id), InMemoryEpisodeStore.factory(id),
                vehicleId -> null, null, fences, null);
        h = new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(engine),
                CriticalEventEngine.VEHICLE_ID, Types.STRING);
        h.open();
    }

    private void process(String json, long procMs) throws Exception {
        h.setStateTtlProcessingTime(procMs);
        h.setProcessingTime(procMs);
        h.processElement(json, procMs);
    }

    /** A simulator feed record (location, ignition, speed km/h) at car time {@code carMs}, processed 500 ms later. */
    private void feed(long carMs, double ignition, double kmh) throws Exception {
        Records r = Records.sim(V, carMs).put("lat", LAT).put("lng", LNG).put("ignitionOn", ignition).put("speed", kmh);
        process(r.json(), carMs + 500);
    }

    /** Samples {@code {t, ignition, kmh}}; every row adds one 60 and one 66 sample (60 first). */
    private static List<double[]> tow(long from, long to, long stepMs, double kmh) {
        List<double[]> out = new ArrayList<>();
        for (long t = from; t <= to; t += stepMs) out.add(new double[]{t, 0.0, kmh});
        return out;
    }

    /** A car-trigger record received at {@code receiveMs}: samples as given, newest of each as the scalar. */
    private static String upload(String syncId, long receiveMs, List<double[]> ignition, List<double[]> speed) {
        Records r = Records.fw(V, receiveMs);
        ObjectNode samples = r.node().putObject("samples");
        put(r, samples, "ignitionOn", ignition);
        put(r, samples, "speed", speed);
        r.node().put("campaignSyncId", syncId);
        return r.json();
    }

    private static void put(Records r, ObjectNode samples, String field, List<double[]> list) {
        if (list == null || list.isEmpty()) return;
        ArrayNode arr = samples.putArray(field);
        double[] newest = null;
        for (double[] s : list) {
            arr.addObject().put("t", (long) s[0]).put("v", s[1]);
            if (newest == null || s[0] >= newest[0]) newest = s;
        }
        r.put(field, newest[1], (long) newest[0]);
    }

    private static List<double[]> ign(List<double[]> rows) {
        List<double[]> out = new ArrayList<>();
        for (double[] row : rows) out.add(new double[]{row[0], row[1]});
        return out;
    }

    private static List<double[]> spd(List<double[]> rows) {
        List<double[]> out = new ArrayList<>();
        for (double[] row : rows) out.add(new double[]{row[0], row[2]});
        return out;
    }

    private void parked() throws Exception {
        feed(T0, 1.0, 0.0);          // ignition on: the parked anchor's location
        feed(T0 + 2_000, 0.0, 0.0);  // ignition off
    }

    /** A 62 s tow at 20 km/h from T0 + 3 s, 100 ms apart, received 1 s after its last sample. */
    private String standardUpload() {
        List<double[]> t = tow(T0 + 3_000, T0 + 65_000, 100, 20.0);
        return upload(SYNC, T0 + 66_000, ign(t), spd(t));
    }

    /** S13 (security review g7b c1 S): no key at any depth named lat/lng/latitude/longitude/location/position. */
    private static void assertNoCoordinateKeys(Object o, String path) {
        if (o instanceof Map) {
            for (Map.Entry<?, ?> e : ((Map<?, ?>) o).entrySet()) {
                String k = String.valueOf(e.getKey()).toLowerCase();
                assertFalse(path + "." + e.getKey(), k.matches(".*(lat|lng|lon|latitude|longitude|location|position).*"));
                assertNoCoordinateKeys(e.getValue(), path + "." + e.getKey());
            }
        } else if (o instanceof List) {
            for (Object x : (List<?>) o) assertNoCoordinateKeys(x, path + "[]");
        }
    }

    private List<InMemoryEpisodeStore.Stored> moved() {
        return store.episodes(V, MOVED);
    }

    // ── tests ────────────────────────────────────────────────────────────────

    @Test
    public void towUploadOpensWithTriggerCar() throws Exception {
        start(rows(true, carForm("62000")));
        parked();
        process(standardUpload(), T0 + 66_000);
        List<InMemoryEpisodeStore.Stored> eps = moved();
        assertEquals(1, eps.size());
        Episode ep = eps.get(0).opened;
        assertEquals("car", ep.trigger);
        assertEquals("cms-critical-vehicle_moved", ep.attributes.get("campaignSyncId"));
        assertEquals(T0 + 63_000, ep.openedAtCarMs);                  // first TRUE at T0 + 3 s, held 60 s
        assertEquals(601, ep.attributes.get("carTriggerSampleCount")); // T0 + 3.0 s .. T0 + 63.0 s, one per 100 ms
        assertTrue(eps.get(0).notified);
        assertEquals("moving_ignition_off", ep.form);
        assertEquals("EVT_VEHICLE_MOVED", ep.alertCode);
        assertEquals(12.4, (Double) ep.attributes.get("peakSpeedMph"), 0.0);
        assertNoCoordinateKeys(ep.attributes, "attributes");
        assertNoCoordinateKeys(ep.evidenceFacts, "evidence");
        assertEquals(0, engine.carTriggerUnknownCampaign());
        assertEquals(0, engine.carTriggerNotConfirmed());
    }

    @Test
    public void feedOnlyOpenStaysCloud() throws Exception {
        start(rows(true, carForm("62000")));
        parked();
        for (int i = 0; i <= 5; i++) feed(T0 + 3_000 + i * 15_000L, 0.0, 20.0);  // 75 s of 15 s readings
        assertEquals(1, moved().size());
        assertEquals("cloud", moved().get(0).opened.trigger);
        assertFalse(moved().get(0).opened.attributes.containsKey("campaignSyncId"));
    }

    @Test
    public void disabledRowCountsUnknownAndOpensNothing() throws Exception {
        start(rows(false, carForm("62000")));
        parked();
        process(standardUpload(), T0 + 66_000);
        assertTrue(moved().isEmpty());
        assertEquals(1, engine.carTriggerUnknownCampaign());
    }

    @Test
    public void rowWithoutCarFormCountsUnknownAndFeedsNoSamples() throws Exception {
        start(rows(true, null));
        parked();
        process(standardUpload(), T0 + 66_000);
        assertTrue("the record's own reading alone can't hold 60 s", moved().isEmpty());
        assertEquals(1, engine.carTriggerUnknownCampaign());
        assertEquals(0, engine.carTriggerNotConfirmed());
    }

    @Test
    public void postTriggerOutsideTheRangeIsRefused() throws Exception {
        for (String post : new String[]{"61999", "90001", "0", "62000.5", "-62000", null}) {
            start(rows(true, carForm(post)));
            parked();
            process(standardUpload(), T0 + 66_000);
            assertTrue("P " + post, moved().isEmpty());
            assertEquals("P " + post, 1, engine.carTriggerRefused());
            h.close();
            h = null;
        }
    }

    @Test
    public void postTriggerAtTheBoundsIsAccepted() throws Exception {
        for (String post : new String[]{"62000", "90000"}) {
            start(rows(true, carForm(post)));
            parked();
            process(standardUpload(), T0 + 66_000);
            assertEquals("P " + post, 1, moved().size());
            assertEquals("P " + post, 0, engine.carTriggerRefused());
            h.close();
            h = null;
        }
    }

    @Test
    public void staleUploadIsRefused() throws Exception {
        start(rows(true, carForm("62000")));
        parked();
        process(standardUpload(), T0 + 65_000 + 60_001);  // newest sample 60.001 s old
        assertTrue(moved().isEmpty());
        assertEquals(1, engine.carTriggerStale());
        assertEquals(0, engine.carTriggerNotConfirmed());
    }

    @Test
    public void uploadAtTheFreshnessCutoffIsAccepted() throws Exception {
        start(rows(true, carForm("62000")));
        parked();
        process(standardUpload(), T0 + 65_000 + 60_000);
        assertEquals(1, moved().size());
        assertEquals(0, engine.carTriggerStale());
    }

    @Test
    public void uploadWithoutIgnitionSamplesIsRefused() throws Exception {
        start(rows(true, carForm("62000")));
        parked();
        List<double[]> t = tow(T0 + 3_000, T0 + 65_000, 100, 20.0);
        process(upload(SYNC, T0 + 66_000, List.of(), spd(t)), T0 + 66_000);
        assertTrue(moved().isEmpty());
        assertEquals(1, engine.carTriggerStale());
    }

    @Test
    public void boundKeepsTheNewestSamples() throws Exception {
        // bound for 62 s: ceil(62000 / 100) + 1 = 621 per input. 700 per input: the oldest 79 of each are dropped.
        start(rows(true, carForm("62000")));
        parked();
        List<double[]> t = tow(T0 + 3_000, T0 + 3_000 + 699 * 100L, 100, 20.0);
        assertEquals(700, t.size());
        // with every sample kept (K6) the hold would open at T0 + 63 s instead
        process(upload(SYNC, T0 + 73_000, ign(t), spd(t)), T0 + 73_000);
        assertEquals(158, engine.carTriggerSamplesDropped());
        assertEquals(1, moved().size());
        assertEquals(T0 + 3_000 + 79 * 100L + 60_000, moved().get(0).opened.openedAtCarMs);
    }

    @Test
    public void invalidSamplesAreSkipped() throws Exception {
        start(rows(true, carForm("62000")));
        parked();
        List<double[]> t = tow(T0 + 3_000, T0 + 65_000, 100, 401 * 1.0);  // 401 km/h: above 400, invalid
        List<double[]> ignBad = new ArrayList<>(ign(t));
        ignBad.set(300, new double[]{ignBad.get(300)[0], 0.5});             // ignition 0.5: invalid
        process(upload(SYNC, T0 + 66_000, ignBad, spd(t)), T0 + 66_000);
        assertTrue(moved().isEmpty());
        assertEquals("once per signal", 2, engine.invalidReadings());
        assertEquals(1, engine.carTriggerNotConfirmed());
    }

    @Test
    public void shortUploadIsNotConfirmed() throws Exception {
        start(rows(true, carForm("62000")));
        parked();
        List<double[]> t = tow(T0 + 3_000, T0 + 33_000, 100, 20.0);       // 30 s only
        process(upload(SYNC, T0 + 34_000, ign(t), spd(t)), T0 + 34_000);
        assertTrue(moved().isEmpty());
        assertEquals(1, engine.carTriggerNotConfirmed());
    }

    @Test
    public void uploadDecidesItsOwnWindowAfterTheFeedStartedTheHold() throws Exception {
        // The 15 s feed holds the first 30 s (T0 + 3 s .. T0 + 33 s) on the shared hold; the upload's own 62 s
        // (T0 + 3 s .. T0 + 65 s) opens on its scratch hold at T0 + 63 s, every sample counted up to there.
        start(rows(true, carForm("62000")));
        parked();
        for (int i = 0; i <= 2; i++) feed(T0 + 3_000 + i * 15_000L, 0.0, 20.0);
        process(standardUpload(), T0 + 66_000);
        assertEquals(1, moved().size());
        Episode ep = moved().get(0).opened;
        assertEquals("car", ep.trigger);
        assertEquals(T0 + 63_000, ep.openedAtCarMs);
        assertEquals(601, ep.attributes.get("carTriggerSampleCount"));
        // late feed records older than the open: ignition on 35 s apart would clear it if taken (K8)
        feed(T0 + 20_000, 1.0, 0.0);
        feed(T0 + 55_000, 1.0, 0.0);
        assertEquals(Episode.Status.OPEN, moved().get(0).status);
        // the next feed reading after the open is taken: ignition on 30 s from T0 + 70 s clears
        feed(T0 + 70_000, 1.0, 0.0);
        feed(T0 + 100_000, 1.0, 0.0);
        assertEquals(Episode.Status.CLEARED, moved().get(0).status);
    }

    @Test
    public void phaseSweepWithTheFeedRunning() throws Exception {
        // Review g7b c1 C1/W1: the 15 s feed keeps reporting through and after the upload. Feed phase φ s after the
        // tow starts (T0 + 3 s); each feed reading is processed 0.5 s after its car time, the upload at T0 + 66 s.
        // The feed completes its hold at T0 + 63 s + φ, processed at T0 + 63.5 s + φ; the upload (processed at
        // T0 + 66 s) wins iff that is later: φ >= 3. Either way exactly one episode.
        int carWins = 0;
        for (int phi = 0; phi <= 14; phi++) {
            start(rows(true, carForm("62000")));
            parked();
            long first = T0 + 3_000 + phi * 1_000L;
            boolean uploaded = false;
            for (long t = first; t <= first + 90_000; t += 15_000) {
                if (!uploaded && t + 500 > T0 + 66_000) {
                    process(standardUpload(), T0 + 66_000);
                    uploaded = true;
                }
                feed(t, 0.0, 20.0);
            }
            assertEquals("phi " + phi, 1, moved().size());
            String trigger = moved().get(0).opened.trigger;
            assertEquals("phi " + phi, phi >= 3 ? "car" : "cloud", trigger);
            if ("car".equals(trigger)) {
                carWins++;
                assertEquals("phi " + phi, T0 + 63_000, moved().get(0).opened.openedAtCarMs);
            }
            assertEquals("phi " + phi, 0, engine.carTriggerNotConfirmed());
            h.close();
            h = null;
        }
        assertEquals(12, carWins);
    }

    @Test
    public void lateUploadAfterTheCloudEpisodeClosedOpensNothing() throws Exception {
        // Review g7b c2 W1: the feed (φ = 1 s) opens cloud at T0 + 64 s, ignition-on readings clear it by T0 + 109 s;
        // the same tow's upload (samples T0 + 3 .. 65 s, still fresh) arrives at T0 + 110 s: no second episode.
        start(rows(true, carForm("62000")));
        parked();
        for (int i = 0; i <= 4; i++) feed(T0 + 4_000 + i * 15_000L, 0.0, 20.0);
        assertEquals("cloud", moved().get(0).opened.trigger);
        feed(T0 + 79_000, 1.0, 0.0);
        feed(T0 + 109_000, 1.0, 0.0);
        assertEquals(Episode.Status.CLEARED, moved().get(0).status);
        List<double[]> t = tow(T0 + 3_000, T0 + 65_000, 100, 20.0);
        process(upload(SYNC, T0 + 110_000, ign(t), spd(t)), T0 + 110_000);
        assertEquals("one episode for one tow", 1, moved().size());
        assertEquals(1, engine.carTriggerNotConfirmed());
        // a new tow after the close still opens from its upload
        List<double[]> t2 = tow(T0 + 200_000, T0 + 262_000, 100, 20.0);
        process(upload(SYNC, T0 + 263_000, ign(t2), spd(t2)), T0 + 263_000);
        assertEquals(2, moved().size());
        assertEquals("car", moved().get(1).opened.trigger);
        assertEquals(T0 + 260_000, moved().get(1).opened.openedAtCarMs);
    }

    @Test
    public void towAfterTheEngineExpiredTheLastOneOpensFromItsUpload() throws Exception {
        // Review g7b c3 W1 (a car with no 15 s feed, F17): tow 1 opens car; the engine's expiry sweep closes it 24 h
        // later in the store only; tow 2, three days on, is one upload: it opens car, not swallowed by the stale open.
        start(rows(true, carForm("62000")));
        parked();
        process(standardUpload(), T0 + 66_000);
        assertEquals("car", moved().get(0).opened.trigger);
        long later = T0 + 26 * 3_600_000L;
        h.setStateTtlProcessingTime(later);
        h.setProcessingTime(later);                                   // the sweep timer (expiresAt + 1) fires
        assertEquals(Episode.Status.EXPIRED, moved().get(0).status);
        long t2 = T0 + 72 * 3_600_000L;
        List<double[]> t = tow(t2, t2 + 62_000, 100, 20.0);
        process(upload(SYNC, t2 + 63_000, ign(t), spd(t)), t2 + 63_000);
        assertEquals(2, moved().size());
        assertEquals("car", moved().get(1).opened.trigger);
        assertEquals(t2 + 60_000, moved().get(1).opened.openedAtCarMs);
        assertEquals(0, engine.carTriggerNotConfirmed());
    }

    @Test
    public void anOpenWhoseStoreWriteThrewIsRetriedByTheNextUpload() throws Exception {
        // Review g7b c4 W1 (feedless car): tow 1's upload completes but the store open throws, so the engine holds no
        // open episode while parked-anchor says open; the car re-triggers 10 min later: that upload opens car.
        start(rows(true, carForm("62000")));
        parked();
        store.failNext("open", 1);
        process(standardUpload(), T0 + 66_000);
        assertTrue(moved().isEmpty());
        List<double[]> t = tow(T0 + 600_000, T0 + 662_000, 100, 20.0);
        process(upload(SYNC, T0 + 663_000, ign(t), spd(t)), T0 + 663_000);
        assertEquals(1, moved().size());
        assertEquals("car", moved().get(0).opened.trigger);
        assertEquals(T0 + 660_000, moved().get(0).opened.openedAtCarMs);
    }

    @Test
    public void ignitionOnInsideTheUploadResetsItsHold() throws Exception {
        // 40 s moving with the ignition off, 1 s on, then 25 s off: no 60 s off-and-moving stretch in the upload
        start(rows(true, carForm("62000")));
        parked();
        List<double[]> t = tow(T0 + 3_000, T0 + 65_000, 100, 20.0);
        for (double[] row : t) {
            if (row[0] >= T0 + 43_000 && row[0] < T0 + 44_000) row[1] = 1.0;
        }
        process(upload(SYNC, T0 + 66_000, ign(t), spd(t)), T0 + 66_000);
        assertTrue(moved().isEmpty());
        assertEquals(1, engine.carTriggerNotConfirmed());
    }

    @Test
    public void uploadAfterACloudOpenAddsNothing() throws Exception {
        start(rows(true, carForm("62000")));
        parked();
        for (int i = 0; i <= 4; i++) feed(T0 + 3_000 + i * 15_000L, 0.0, 20.0);  // opens at T0 + 63 s, cloud
        assertEquals(1, moved().size());
        List<double[]> t = tow(T0 + 3_000, T0 + 70_000, 100, 20.0);
        process(upload(SYNC, T0 + 71_000, ign(t), spd(t)), T0 + 71_000);
        assertEquals(1, moved().size());
        assertEquals("cloud", moved().get(0).opened.trigger);
        assertEquals(0, engine.carTriggerNotConfirmed());
    }

    @Test
    public void sameTimeSamplesMakeOneReading() throws Exception {
        // 60 and 66 sampled at the same instants: each instant is one reading with both values. Were the speed
        // sample read as a second reading at the same time, the evaluator would skip it and the hold never opens.
        start(rows(true, carForm("62000")));
        parked();
        List<double[]> t = tow(T0 + 3_000, T0 + 65_000, 1_000, 20.0);
        process(upload(SYNC, T0 + 66_000, ign(t), spd(t)), T0 + 66_000);
        assertEquals(1, moved().size());
        assertEquals(61, moved().get(0).opened.attributes.get("carTriggerSampleCount"));
    }

    @Test
    public void movedCampaignCountedOnceWithStageRules() throws Exception {
        JsonNode row = MAPPER.readTree("{\"event_id\":\"critical_event.tire_fast_leak\",\"kind\":\"event\","
                + "\"rule_version\":1,\"alert_code\":\"EVT_TIRE_FAST_LEAK\",\"severity_hint\":\"NOTICE\","
                + "\"rule_type\":\"condition\",\"enabled\":true,\"condition\":\"signal(66) > 1000\","
                + "\"inputs\":[{\"signal_id\":66,\"unit\":\"km/h\",\"max_interval_ms\":60000,\"valid_min\":0,"
                + "\"valid_max\":1100}],\"clear\":{\"condition\":\"signal(66) < 900\",\"hold_ms\":60000,"
                + "\"max_open_ms\":3600000}}");
        start(rows(false, carForm("62000")), EngineHarness.rules(List.of(row), catalog()));
        parked();
        process(standardUpload(), T0 + 66_000);
        assertEquals(1, engine.carTriggerUnknownCampaign());
    }

    @Test
    public void otherCriticalCampaignsAreUntouched() throws Exception {
        start(rows(true, carForm("62000")));
        parked();
        List<double[]> t = tow(T0 + 3_000, T0 + 65_000, 100, 20.0);
        process(upload("cms-critical-tire_blowout@0123456789ab", T0 + 66_000, ign(t), spd(t)), T0 + 66_000);
        assertTrue("another campaign's samples never reach the moved evaluator", moved().isEmpty());
    }
}
