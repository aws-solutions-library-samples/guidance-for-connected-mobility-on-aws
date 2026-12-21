// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.ObjectInputStream;
import java.io.ObjectOutputStream;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicLong;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import org.junit.Test;

import com.cms.telemetry.ota.OtaStatusProcessor.CampaignTableWriter;
import com.cms.telemetry.ota.OtaStatusProcessor.Hold;
import com.cms.telemetry.ota.OtaStatusProcessor.Outputs;
import com.cms.telemetry.ota.OtaStatusProcessor.Thresholds;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveHalted;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveStage;
import com.cms.telemetry.ota.OtaStatusRecords.ControlOut;
import com.meridian.ota.v1.OtaState;

import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemRequest;

/**
 * T5.5d gaps of the OTA status app: {@code WAVE_READY#<n>} evidence (D28 W1), thresholds from the campaign row, halt
 * republish until read back (D29, D30) and stall detection ("Flink apps" item 3).
 */
public class OtaStatusGapsTest {

    private static final String TABLE = "cms-staging-ota-campaigns";
    private static final long T0 = 1_765_000_000_000L;
    private static final long WINDOW = 15 * 60_000L;
    private static final long SLIDE = 60_000L;
    private static final long WATCH = 60_000L;

    static final class Recording implements Outputs {
        private static final long serialVersionUID = 1L;
        final List<WaveHalted> halted = new ArrayList<>();
        final List<Hold> holds = new ArrayList<>();
        final List<String> metrics = new ArrayList<>();

        @Override
        public void waveHalted(WaveHalted record) {
            halted.add(record);
        }

        @Override
        public void hold(Hold hold) {
            holds.add(hold);
        }

        @Override
        public void metric(String name) {
            metrics.add(name);
        }
    }

    private static String vin(int i) {
        return String.format("MRDN%013d", i);
    }

    private static AttributeValue num(String v) {
        return AttributeValue.builder().n(v).build();
    }

    private static AttributeValue str(String v) {
        return AttributeValue.builder().s(v).build();
    }

    private static void rowThresholds(FakeCampaignTable ddb, String maxFailureRate, long maxCritical, long minTerminal,
            long watchMs) {
        ddb.row.put("status", str("RUNNING"));
        ddb.row.put("thresholds", AttributeValue.builder().m(Map.of(
                "maxFailureRate", num(maxFailureRate),
                "maxCriticalEvents", num(Long.toString(maxCritical)),
                "minTerminal", num(Long.toString(minTerminal)))).build());
        ddb.row.put("watchWindowMs", num(Long.toString(watchMs)));
    }

    private static WaveStage stage(Outputs out, Thresholds th) {
        return new WaveStage("camp-1", 1, th, new CampaignTableWriter(TABLE), out);
    }

    private static WaveStage stage(Outputs out) {
        return stage(out, new Thresholds(0.2, 0.05, WINDOW, SLIDE));
    }

    /** {@code n} admitted cars at T0 + i s; the first {@code failed} FAILED, the rest {@code rest}. */
    private static void cars(WaveStage w, int n, int failed, OtaState rest, long base) {
        for (int i = 0; i < n; i++) {
            w.onAdmitted(vin(i));
            w.onCarState(vin(i), i < failed ? OtaState.OTA_STATE_FAILED : rest, base + i * 1_000L);
        }
    }

    private static String placeholderFor(UpdateItemRequest r, String attribute) {
        for (Map.Entry<String, String> e : r.expressionAttributeNames().entrySet()) {
            if (attribute.equals(e.getValue())) {
                return e.getKey();
            }
        }
        return null;
    }

    private static List<UpdateItemRequest> readyWrites(FakeCampaignTable ddb) {
        List<UpdateItemRequest> out = new ArrayList<>();
        for (UpdateItemRequest r : ddb.attempted) {
            for (String name : r.expressionAttributeNames().values()) {
                if (name.startsWith("WAVE_READY#")) {
                    out.add(r);
                }
            }
        }
        return out;
    }

    // ------------------------------------------------------------- WAVE_READY

    @Test
    public void aHealthyWaveWritesWaveReadyOnceAfterItsWatchWindowWithEvidence() {
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        rowThresholds(ddb, "0.25", 0, 2, WATCH);
        Recording out = new Recording();
        WaveStage w = stage(out);
        w.attachMembers((cid, n, nowMs) -> 4); // 5S T1: the wave is signed over 4 cars
        cars(w, 4, 1, OtaState.OTA_STATE_INSTALLED, T0);
        long watchEnd = T0 + 3_000L + WATCH;

        clock.set(watchEnd - 1);
        assertFalse(w.evaluate(ddb, watchEnd - 1, clock::get));
        assertTrue("nothing before the watch window ends", readyWrites(ddb).isEmpty());

        clock.set(watchEnd + 5);
        assertFalse(w.evaluate(ddb, watchEnd, clock::get));
        List<UpdateItemRequest> writes = readyWrites(ddb);
        assertEquals(1, writes.size());
        UpdateItemRequest r = writes.get(0);
        String ph = placeholderFor(r, "WAVE_READY#2");
        assertNotNull("wave 1 healthy unlocks WAVE_READY#2 (signing.py reads WAVE_READY#<wave opened>)", ph);
        assertTrue("absent-conditional: " + r.conditionExpression(),
                r.conditionExpression().contains("attribute_not_exists(" + ph + ")"));
        String statusPh = placeholderFor(r, "status");
        Matcher cond = Pattern.compile(Pattern.quote(statusPh) + "\\s*=\\s*(:\\w+)").matcher(r.conditionExpression());
        assertTrue(cond.find());
        assertEquals("RUNNING", r.expressionAttributeValues().get(cond.group(1)).s());
        assertFalse("never writes status: " + r.updateExpression(), r.updateExpression().contains(statusPh));
        Matcher m = Pattern.compile(Pattern.quote(ph) + "\\s*=\\s*(:\\w+)").matcher(r.updateExpression());
        assertTrue(m.find());
        Map<String, AttributeValue> ev = r.expressionAttributeValues().get(m.group(1)).m();
        assertEquals("4", ev.get("terminalCount").n());
        assertEquals("1", ev.get("failedCount").n());
        assertEquals("0.250000", ev.get("failureRate").n());
        assertEquals("0", ev.get("criticalEventCount").n());
        assertEquals(Long.toString(watchEnd), ev.get("watchWindowEndMs").n());
        assertTrue("writtenAtMs after the watch window", Long.parseLong(ev.get("writtenAtMs").n()) >= watchEnd);

        clock.set(watchEnd + 120_000);
        w.evaluate(ddb, watchEnd + 60_000, clock::get);
        w.evaluate(ddb, watchEnd + 120_000, clock::get);
        assertEquals("once per wave", 1, readyWrites(ddb).size());
        assertTrue(out.halted.isEmpty());
    }

    @Test
    public void waveReadyWaitsForEveryAdmittedCarToBeTerminal() {
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        rowThresholds(ddb, "0.25", 0, 2, WATCH);
        WaveStage w = stage(new Recording());
        cars(w, 4, 0, OtaState.OTA_STATE_INSTALLED, T0);
        w.onAdmitted(vin(9));
        w.onCarState(vin(9), OtaState.OTA_STATE_AWAITING_SAFE_POINT, T0);
        clock.set(T0 + 10 * WATCH);
        w.evaluate(ddb, T0 + 10 * WATCH, clock::get);
        assertTrue(readyWrites(ddb).isEmpty());
    }

    @Test
    public void waveReadyIsNotWrittenAboveTheRowFailureRateEvenIfTheJobParamAllowsIt() {
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        rowThresholds(ddb, "0.2", 0, 2, WATCH);
        Recording out = new Recording();
        // Job parameter 0.5 would allow 1/4; the row's 0.2 does not.
        WaveStage w = stage(out, new Thresholds(0.5, 0.05, WINDOW, SLIDE));
        cars(w, 4, 1, OtaState.OTA_STATE_INSTALLED, T0);
        long now = T0 + 2 * WINDOW + WATCH; // terminals outside the halt window: only readiness is in play
        clock.set(now);
        assertFalse(w.evaluate(ddb, now, clock::get));
        assertTrue("1/4 > row maxFailureRate 0.2: no WAVE_READY", readyWrites(ddb).isEmpty());
    }

    @Test
    public void waveReadyUsesTheExactRateNotTheRoundedOne() {
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        // 1/3 = 0.3333333... exceeds 0.333333 although it rounds to it (signing.py also checks the exact rate).
        rowThresholds(ddb, "0.333333", 0, 2, WATCH);
        WaveStage w = stage(new Recording(), new Thresholds(0.5, 0.05, WINDOW, SLIDE));
        cars(w, 3, 1, OtaState.OTA_STATE_INSTALLED, T0);
        long now = T0 + 2 * WINDOW + WATCH;
        clock.set(now);
        w.evaluate(ddb, now, clock::get);
        assertTrue(readyWrites(ddb).isEmpty());
    }

    @Test
    public void waveReadyIsNotWrittenWhenCriticalEventsExceedTheRowCap() {
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        rowThresholds(ddb, "0.5", 0, 2, WATCH);
        WaveStage w = stage(new Recording(), new Thresholds(0.5, 10.0, WINDOW, SLIDE));
        cars(w, 4, 0, OtaState.OTA_STATE_INSTALLED, T0);
        w.onCriticalEvent(vin(0), T0 + 10_000L);
        long now = T0 + 2 * WINDOW + WATCH;
        clock.set(now);
        w.evaluate(ddb, now, clock::get);
        assertTrue(readyWrites(ddb).isEmpty());
    }

    // ------------------------------------------------------ row thresholds

    @Test
    public void theRowFailureRateReplacesTheJobParameterForHalts() {
        AtomicLong clock = new AtomicLong(T0 + WINDOW);
        FakeCampaignTable lax = new FakeCampaignTable(clock);
        rowThresholds(lax, "0.5", 100, 1, WATCH);
        WaveStage w = stage(new Recording());
        cars(w, 10, 3, OtaState.OTA_STATE_INSTALLED, T0);
        assertFalse("job param 0.2 would halt 3/10; row 0.5 does not", w.evaluate(lax, T0 + WINDOW, clock::get));
        for (UpdateItemRequest r : lax.attempted) {
            assertFalse("no halt write", r.expressionAttributeNames().containsValue("haltHistory"));
        }

        FakeCampaignTable strict = new FakeCampaignTable(clock);
        rowThresholds(strict, "0.1", 100, 1, WATCH);
        Recording out = new Recording();
        WaveStage s = stage(out, new Thresholds(0.5, 0.05, WINDOW, SLIDE));
        cars(s, 10, 2, OtaState.OTA_STATE_INSTALLED, T0);
        assertTrue("row 0.1 halts 2/10 though the job param is 0.5", s.evaluate(strict, T0 + WINDOW, clock::get));
        assertEquals(1, out.halted.size());
    }

    @Test
    public void aRowWithoutThresholdsFallsBackToJobParameters() {
        AtomicLong clock = new AtomicLong(T0 + WINDOW);
        FakeCampaignTable ddb = new FakeCampaignTable(clock); // empty row
        WaveStage w = stage(new Recording());
        cars(w, 10, 3, OtaState.OTA_STATE_INSTALLED, T0);
        assertTrue(w.evaluate(ddb, T0 + WINDOW, clock::get));
    }

    @Test
    public void aMalformedThresholdHaltsNothingAndReadiesNothing() {
        for (AttributeValue bad : List.of(str("abc"), num("1.5"), num("-0.1"))) {
            AtomicLong clock = new AtomicLong(T0 + WINDOW);
            FakeCampaignTable ddb = new FakeCampaignTable(clock);
            ddb.row.put("thresholds", AttributeValue.builder().m(Map.of("maxFailureRate", bad)).build());
            Recording out = new Recording();
            WaveStage w = stage(out);
            cars(w, 10, 5, OtaState.OTA_STATE_INSTALLED, T0);
            assertFalse("malformed " + bad + " halts nothing", w.evaluate(ddb, T0 + WINDOW, clock::get));
            clock.set(T0 + 10 * WINDOW);
            assertFalse(w.evaluate(ddb, T0 + 10 * WINDOW, clock::get));
            assertTrue("no write at all for " + bad, ddb.attempted.isEmpty());
            assertTrue(out.metrics.contains(OtaStatusProcessor.METRIC_THRESHOLDS_MALFORMED));
        }
        AtomicLong clock = new AtomicLong(T0 + WINDOW);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        ddb.row.put("thresholds", AttributeValue.builder().m(Map.of("minTerminal", num("2.5"))).build());
        WaveStage w = stage(new Recording());
        cars(w, 10, 5, OtaState.OTA_STATE_INSTALLED, T0);
        assertFalse("non-integer minTerminal is malformed", w.evaluate(ddb, T0 + WINDOW, clock::get));
        assertTrue(ddb.attempted.isEmpty());
    }

    // ----------------------------------------------------------- halt republish

    private static WaveStage halting(Recording out) {
        WaveStage w = stage(out);
        cars(w, 10, 3, OtaState.OTA_STATE_DOWNLOADING, T0);
        return w;
    }

    @Test
    public void anUnconfirmedHaltIsRepublishedUnchangedUntilReadBack() {
        AtomicLong clock = new AtomicLong(T0 + WINDOW);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        WaveStage w = stage(OtaStatusWaveFunction.BufferedOutputs.INSTANCE);
        cars(w, 10, 3, OtaState.OTA_STATE_DOWNLOADING, T0);
        ControlOut first = OtaStatusWaveFunction.evaluate(w, ddb, T0 + WINDOW, clock::get);
        assertNotNull(first);
        clock.addAndGet(60_000);
        ControlOut again = OtaStatusWaveFunction.evaluate(w, ddb, T0 + WINDOW + SLIDE, clock::get);
        assertNotNull("not read back from ota-control yet: republished", again);
        assertEquals("same key", first.key, again.key);
        assertEquals("same record: holdIssuedAtMs and holdVins unchanged", first.json, again.json);
        assertEquals("the halt is written once", 1, ddb.attempted.size());

        assertTrue(first.json.contains("\"" + vin(3) + "\""));
        w.confirmHaltPublished(OtaSyncRecords.parseControl(first.json).holdIssuedAtMs);
        assertNull("confirmed: nothing more", OtaStatusWaveFunction.evaluate(w, ddb, T0 + WINDOW + 2 * SLIDE,
                clock::get));
        assertEquals(1, ddb.attempted.size());
    }

    @Test
    public void aRestoredStageRepublishesTheSameHaltAndReplayIsIdempotent() throws Exception {
        AtomicLong clock = new AtomicLong(T0 + WINDOW);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        WaveStage w = stage(OtaStatusWaveFunction.BufferedOutputs.INSTANCE);
        cars(w, 10, 3, OtaState.OTA_STATE_DOWNLOADING, T0);
        ControlOut first = OtaStatusWaveFunction.evaluate(w, ddb, T0 + WINDOW, clock::get);
        assertNotNull(first);

        WaveStage restored = roundTrip(w);
        clock.addAndGet(3_600_000);
        ControlOut r1 = OtaStatusWaveFunction.evaluate(restored, ddb, T0 + WINDOW + SLIDE, clock::get);
        ControlOut r2 = OtaStatusWaveFunction.evaluate(restored, ddb, T0 + WINDOW + 2 * SLIDE, clock::get);
        assertNotNull(r1);
        assertEquals(first.key, r1.key);
        assertEquals("same holdIssuedAtMs and holdVins after restore", first.json, r1.json);
        assertEquals("replay is idempotent", r1.json, r2.json);
        assertEquals("no second halt write", 1, ddb.attempted.size());
    }

    @Test
    public void aHaltCommittedBeforeACrashThatLostItsStateIsRecoveredFromTheRow() {
        AtomicLong clock = new AtomicLong(T0 + WINDOW);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        ddb.conditionFails = true; // the row is already HALTED
        ddb.row.put("status", str("HALTED"));
        ddb.row.put("haltHistory", AttributeValue.builder().l(AttributeValue.builder().m(Map.of(
                "wave", num("1"), "kind", str("SYSTEM"), "decidedAtMs", num(Long.toString(T0 + 600_000L)),
                "reason", str("FAILURE_RATE"))).build()).build());
        Recording out = new Recording();
        WaveStage w = halting(out);
        assertTrue("recovered and published", w.evaluate(ddb, T0 + WINDOW, clock::get));
        assertEquals(1, out.halted.size());
        WaveHalted h = out.halted.get(0);
        assertEquals(T0 + 600_000L, h.decidedAtMs);
        assertEquals("FAILURE_RATE", h.reason);
        assertTrue(out.metrics.contains(OtaStatusProcessor.METRIC_HALT_RECOVERED));
        assertTrue(w.evaluate(ddb, T0 + WINDOW + SLIDE, clock::get));
        assertEquals("republish keeps holdIssuedAtMs", h.holdIssuedAtMs, out.halted.get(1).holdIssuedAtMs);
        assertEquals("one halt write attempt", 1, ddb.attempted.size());
    }

    @Test
    public void anOperatorHaltOnTheRowIsNotRepublishedAsASystemHalt() {
        AtomicLong clock = new AtomicLong(T0 + WINDOW);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        ddb.conditionFails = true;
        ddb.row.put("status", str("HALTED"));
        ddb.row.put("haltHistory", AttributeValue.builder().l(AttributeValue.builder().m(Map.of(
                "wave", num("1"), "kind", str("OPERATOR"), "decidedAtMs", num(Long.toString(T0)),
                "reason", str("manual"))).build()).build());
        Recording out = new Recording();
        assertFalse(halting(out).evaluate(ddb, T0 + WINDOW, clock::get));
        assertTrue(out.halted.isEmpty());
        assertTrue(out.holds.isEmpty());
    }

    // ------------------------------------------------------------------ stall

    @Test
    public void aStalledCarCountsAsFailedForWaveHealth() {
        long stall = 10 * 60_000L;
        Thresholds th = new Thresholds(0.2, 0.05, WINDOW, SLIDE, stall, -1L, 1L, 3_600_000L);
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        Recording out = new Recording();
        WaveStage w = stage(out, th);
        // 1 FAILED, 7 INSTALLED, 2 DOWNLOADING; 1/8 = 0.125 is healthy, (1+2)/10 = 0.3 is not.
        for (int i = 0; i < 10; i++) {
            w.onAdmitted(vin(i));
            w.onCarState(vin(i), i == 0 ? OtaState.OTA_STATE_FAILED
                    : i < 8 ? OtaState.OTA_STATE_INSTALLED : OtaState.OTA_STATE_DOWNLOADING, T0);
        }
        w.onAdmitted(vin(20));
        w.onCarState(vin(20), OtaState.OTA_STATE_AWAITING_SAFE_POINT, T0); // waiting, not stalled
        clock.set(T0 + stall - 1);
        assertFalse("not stalled yet", w.evaluate(ddb, T0 + stall - 1, clock::get));
        assertTrue(out.metrics.isEmpty());
        clock.set(T0 + stall);
        assertTrue("two stalled cars push the failure rate over 0.2", w.evaluate(ddb, T0 + stall, clock::get));
        assertEquals(2, out.metrics.stream().filter(OtaStatusProcessor.METRIC_STALLED_CARS::equals).count());
    }

    private static WaveStage roundTrip(WaveStage w) throws Exception {
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        try (ObjectOutputStream o = new ObjectOutputStream(bytes)) {
            o.writeObject(w);
        }
        try (ObjectInputStream i = new ObjectInputStream(new ByteArrayInputStream(bytes.toByteArray()))) {
            return (WaveStage) i.readObject();
        }
    }
}
