// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicLong;

import org.apache.flink.api.common.state.ReadOnlyBroadcastState;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.streaming.api.operators.co.CoBroadcastWithKeyedOperator;
import org.apache.flink.streaming.runtime.streamrecord.StreamRecord;
import org.apache.flink.streaming.util.KeyedTwoInputStreamOperatorTestHarness;
import org.junit.Test;

import com.cms.telemetry.ota.OtaStatusProcessor.CampaignTableWriter;
import com.cms.telemetry.ota.OtaStatusProcessor.Hold;
import com.cms.telemetry.ota.OtaStatusProcessor.Outputs;
import com.cms.telemetry.ota.OtaStatusProcessor.Thresholds;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveHalted;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveStage;
import com.cms.telemetry.ota.OtaStatusRecords.ControlOut;
import com.cms.telemetry.ota.OtaStatusRecords.StatusEvent;
import com.cms.telemetry.ota.OtaStatusRecords.VinInput;
import com.cms.telemetry.ota.OtaStatusRecords.WaveInput;
import com.cms.telemetry.ota.OtaSyncRecords.Control;
import com.meridian.ota.v1.OtaState;
import com.meridian.ota.v1.ReasonCode;

import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

/**
 * Group 5 review cycle 1 fixes of the OTA status app: the watch-window limit on halt evidence, car time compared with
 * car time, critical-episode de-duplication, and latest-wins on the broadcast {@code ota-control} state (D7, D30).
 */
public class OtaStatusReviewFixesTest {

    private static final String TABLE = "cms-staging-ota-campaigns";
    private static final String CID = "camp-1";
    private static final long T0 = 1_765_000_000_000L;
    private static final long WINDOW = 15 * 60_000L;
    private static final long SLIDE = 60_000L;
    private static final long WATCH = 60_000L;
    private static final long HOUR = 3_600_000L;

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

    /** A RUNNING row that halts on more than {@code maxCritical} episodes, with watch window {@link #WATCH}. */
    private static FakeCampaignTable row(AtomicLong clock, long maxCritical) {
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        ddb.row.put("status", AttributeValue.builder().s("RUNNING").build());
        ddb.row.put("thresholds", AttributeValue.builder().m(Map.of(
                "maxFailureRate", num("0.5"),
                "maxCriticalEvents", num(Long.toString(maxCritical)),
                "minTerminal", num("1"))).build());
        ddb.row.put("watchWindowMs", num(Long.toString(WATCH)));
        return ddb;
    }

    private static WaveStage stage(Recording out) {
        return new WaveStage(CID, 1, new Thresholds(0.5, 0.05, WINDOW, SLIDE), new CampaignTableWriter(TABLE), out);
    }

    /** One admitted car INSTALLED at cloud time {@code cloudAt} and car time {@code carAt}, plus one episode. */
    private static boolean haltsWith(long cloudAt, long carAt, long openedCar, long nowMs) {
        AtomicLong clock = new AtomicLong(nowMs);
        Recording out = new Recording();
        WaveStage w = stage(out);
        w.onAdmitted(vin(0));
        w.onCarState(vin(0), OtaState.OTA_STATE_INSTALLED, cloudAt, carAt);
        w.onCriticalEvent(vin(0), openedCar, OtaStatusRecords.episodeDedupKey(null, "P0", openedCar));
        boolean emitted = w.evaluate(row(clock, 0), nowMs, clock::get);
        assertEquals(emitted, !out.halted.isEmpty());
        return emitted;
    }

    // ------------------------------------------------------------- 1: watch-window limit

    @Test
    public void anEpisodeInsideTheWatchWindowHalts() {
        assertTrue(haltsWith(T0, T0, T0 + WATCH / 2, T0 + 3 * WATCH));
    }

    @Test
    public void anEpisodeAfterTheWatchWindowDoesNotHalt() {
        // Opened 2 watch windows after install, inside the 15-minute evaluation window: not post-install evidence.
        assertFalse("episode after installedAt + watchWindowMs must not halt",
                haltsWith(T0, T0, T0 + 2 * WATCH, T0 + 3 * WATCH));
    }

    @Test
    public void aCarWhoseWatchWindowEndedBeforeTheEvaluationWindowDoesNotCount() {
        // Install car time unknown (episodes would count, fail closed), but the car's watch window ended long before
        // the evaluation window, so the car is not in it at all.
        assertFalse(haltsWith(T0, 0L, T0 + 10 * WINDOW, T0 + 10 * WINDOW));
    }

    // ------------------------------------------------------------- 2: car time vs car time

    @Test
    public void anInstalledStatusArrivingAfterItsEpisodeStillCounts() {
        // The car installs at car T0 + 5 s, reboots, opens an episode at car T0 + 10 s, and reconnects 5 minutes later:
        // the episode is read first, the INSTALLED status after it.
        AtomicLong clock = new AtomicLong(T0 + 6 * 60_000L);
        Recording out = new Recording();
        WaveStage w = stage(out);
        w.onAdmitted(vin(0));
        w.onCriticalEvent(vin(0), T0 + 10_000L, OtaStatusRecords.episodeDedupKey("ep-1", "P0", T0 + 10_000L));
        w.onCarState(vin(0), OtaState.OTA_STATE_INSTALLED, T0 + 5 * 60_000L, T0 + 5_000L);
        assertTrue("episode 5 s after the car's install counts though its INSTALLED came later",
                w.evaluate(row(clock, 0), clock.get(), clock::get));
        assertEquals(1, out.halted.size());
    }

    @Test
    public void aCarClockAheadOfCloudTimeStillCounts() {
        assertTrue(haltsWith(T0, T0 + HOUR, T0 + HOUR + 10_000L, T0 + 60_000L));
    }

    @Test
    public void aCarClockBehindCloudTimeStillCounts() {
        assertTrue(haltsWith(T0, T0 - HOUR, T0 - HOUR + 10_000L, T0 + 60_000L));
    }

    @Test
    public void anUnknownInstallCarTimeCountsTheEpisode() {
        // carTimeMs 0: no car-time comparison possible, so the episode counts (fail closed) wherever it lies.
        assertTrue(haltsWith(T0, 0L, T0 - 5 * HOUR, T0 + 60_000L));
    }

    @Test
    public void aCarTimeSkewedFromIngestTimeMakesTheInstallCarTimeUnknown() {
        // Cycle 2 W2: a wrong but positive car clock is the real signal, not a NOT_SYNCHRONISED reason on INSTALLED.
        long ingest = T0;
        long bound = OtaStatusVinFunction.MAX_CAR_CLOCK_SKEW_MS;
        assertEquals(5 * 60_000L, bound);
        assertEquals(T0 + bound, OtaStatusVinFunction.carTimeOf(installedAt(T0 + bound), ingest));
        assertEquals(T0 - bound, OtaStatusVinFunction.carTimeOf(installedAt(T0 - bound), ingest));
        assertEquals("car clock ahead by more than 5 min", 0L,
                OtaStatusVinFunction.carTimeOf(installedAt(T0 + bound + 1), ingest));
        assertEquals("car clock behind by more than 5 min", 0L,
                OtaStatusVinFunction.carTimeOf(installedAt(T0 - HOUR), ingest));
        assertEquals(0L, OtaStatusVinFunction.carTimeOf(installedAt(0L), ingest));
        // An unknown install car time counts an episode the skewed car time would have placed before the install.
        assertTrue(haltsWith(T0, OtaStatusVinFunction.carTimeOf(installedAt(T0 + HOUR), ingest), T0 + 10_000L,
                T0 + 60_000L));
    }

    private static StatusEvent installedAt(long carTimeMs) {
        return new StatusEvent(vin(0), "offer-1", CID, OtaState.OTA_STATE_INSTALLED, 3, carTimeMs, 100,
                ReasonCode.REASON_CODE_UNSPECIFIED.name());
    }

    /** One car INSTALLED (arrived {@code T0}, car time {@code T0}); one episode opened before it, arriving later. */
    private static boolean haltsWithEarlyOpenedEpisode(long episodeArrivedMs) {
        AtomicLong clock = new AtomicLong(T0 + 60_000L);
        Recording out = new Recording();
        WaveStage w = stage(out);
        w.onAdmitted(vin(0));
        w.onCarState(vin(0), OtaState.OTA_STATE_INSTALLED, T0, T0, T0);
        // The car clock reset by the install's reboot: the episode's car time is before the install's.
        long opened = T0 - HOUR;
        w.onCriticalEvent(vin(0), opened, OtaStatusRecords.episodeDedupKey("ep-r", "P0", opened), episodeArrivedMs);
        boolean emitted = w.evaluate(row(clock, 0), clock.get(), clock::get);
        assertEquals(emitted, !out.halted.isEmpty());
        return emitted;
    }

    @Test
    public void anEpisodeOpenedBeforeTheInstallCountsIfItArrivedAfterTheInstalledStatus() {
        assertTrue("arrived after the INSTALLED status: counts (fail closed)",
                haltsWithEarlyOpenedEpisode(T0 + 30_000L));
        assertFalse("arrived before the INSTALLED status: a pre-install episode", haltsWithEarlyOpenedEpisode(T0 - 1));
    }

    // ------------------------------------------------------------- 4: episode de-duplication

    private static long countedEpisodes(String... records) {
        // maxCriticalEvents = 1: halts only on a second distinct episode.
        AtomicLong clock = new AtomicLong(T0 + 2 * WATCH);
        Recording out = new Recording();
        WaveStage w = stage(out);
        w.onAdmitted(vin(0));
        w.onCarState(vin(0), OtaState.OTA_STATE_INSTALLED, T0, T0);
        for (String json : records) {
            VinInput in = OtaStatusRecords.parseCritical(json);
            w.onCriticalEvent(in.vin, in.openedAtCarMs, in.episodeKey);
        }
        w.evaluate(row(clock, 1), clock.get(), clock::get);
        return out.halted.size();
    }

    private static String rec(String episodeKey, String alertCode, long opened) {
        return "{\"vehicleId\":\"" + vin(0) + "\",\"alertCode\":\"" + alertCode + "\",\"openedAtCarMs\":" + opened
                + (episodeKey == null ? "" : ",\"episodeKey\":\"" + episodeKey + "\"") + "}";
    }

    @Test
    public void twoRecordsOfOneEpisodeCountOnceByEpisodeKey() {
        assertEquals("same episodeKey: one episode, no halt above 1", 0,
                countedEpisodes(rec("ep-1", "P0", T0 + 1_000L), rec("ep-1", "P0", T0 + 2_000L)));
        assertEquals("two episodeKeys: halt", 1,
                countedEpisodes(rec("ep-1", "P0", T0 + 1_000L), rec("ep-2", "P0", T0 + 1_000L)));
    }

    @Test
    public void withoutEpisodeKeyTheAlertCodeAndOpenTimeDeduplicate() {
        assertEquals(0, countedEpisodes(rec(null, "P0", T0 + 1_000L), rec(null, "P0", T0 + 1_000L)));
        assertEquals(1, countedEpisodes(rec(null, "P0", T0 + 1_000L), rec(null, "P1", T0 + 1_000L)));
    }

    @Test
    public void theEpisodeKeyIsOptionalAndSurvivesTheCodecs() throws Exception {
        VinInput in = OtaStatusRecords.parseCritical(rec(null, "P0", T0));
        assertEquals("a:P0#" + T0, in.episodeKey);
        assertEquals("k:ep-9", OtaStatusRecords.parseCritical(rec("ep-9", "P0", T0)).episodeKey);
        OtaCodecs.VinInputCodec vc = new OtaCodecs.VinInputCodec();
        org.apache.flink.core.memory.DataOutputSerializer o = new org.apache.flink.core.memory.DataOutputSerializer(64);
        vc.write(in, o);
        assertEquals(in.episodeKey, vc.read(new org.apache.flink.core.memory.DataInputDeserializer(o.getCopyOfBuffer()))
                .episodeKey);
        OtaCodecs.WaveInputCodec wc = new OtaCodecs.WaveInputCodec();
        WaveInput wi = new WaveInput(CID, 1, vin(0), OtaState.OTA_STATE_INSTALLED, T0, T0 - 7L, null);
        o.clear();
        wc.write(wi, o);
        WaveInput back = wc.read(new org.apache.flink.core.memory.DataInputDeserializer(o.getCopyOfBuffer()));
        assertEquals(T0 - 7L, back.carMs);
        assertEquals(null, back.episodeKey);
    }

    // ------------------------------------------------------------- 5: broadcast latest-wins

    private static KeyedTwoInputStreamOperatorTestHarness<String, WaveInput, Control, ControlOut> harness()
            throws Exception {
        KeyedTwoInputStreamOperatorTestHarness<String, WaveInput, Control, ControlOut> h =
                new KeyedTwoInputStreamOperatorTestHarness<>(
                        new CoBroadcastWithKeyedOperator<>(new OtaStatusWaveFunction("ota-campaigns", "us-west-2",
                                new Thresholds(0.2, 0.05, WINDOW, SLIDE)),
                                Collections.singletonList(OtaStatusWaveFunction.CONTROL)),
                        new OtaStatusProcessor.WaveKey(), null, Types.STRING);
        h.open();
        h.setProcessingTime(T0);
        return h;
    }

    private static ReadOnlyBroadcastState<String, Control> control(
            KeyedTwoInputStreamOperatorTestHarness<String, WaveInput, Control, ControlOut> h) throws Exception {
        return SavepointScenarios.op(h).getOperatorStateBackend().getBroadcastState(OtaStatusWaveFunction.CONTROL);
    }

    private static Control halt(long holdIssuedAtMs) {
        return new Control(Control.WAVE_HALTED, CID, 1, holdIssuedAtMs, holdIssuedAtMs - 10L, holdIssuedAtMs, null);
    }

    private static Control open(long issuedAtMs) {
        return new Control(Control.WAVE_OPENED, CID, 1, issuedAtMs, 0L, 0L, null);
    }

    /** A stage holding its own halt with {@code holdIssuedAtMs}. */
    private static WaveStage haltedStage(long holdIssuedAtMs) {
        WaveStage s = stage(new Recording());
        s.halted = true;
        s.haltRecord = new WaveHalted(CID, 1, holdIssuedAtMs - 10L, "FAILURE_RATE", holdIssuedAtMs);
        s.haltHoldVins = new ArrayList<>();
        return s;
    }

    @Test
    public void anOlderHaltAfterANewerOneDoesNotReplaceIt() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, WaveInput, Control, ControlOut> h = harness()) {
            h.processElement2(new StreamRecord<>(open(T0 + 300L)));
            h.processElement2(new StreamRecord<>(halt(T0 + 400L)));
            h.processElement2(new StreamRecord<>(halt(T0 + 200L))); // replayed, older
            ReadOnlyBroadcastState<String, Control> c = control(h);
            assertEquals(T0 + 400L, c.get(CID + "#1#HALT").holdIssuedAtMs);
            // Newest halt (400) is after the open (300): the wave stays closed and is not evaluated.
            assertEquals(OtaStatusWaveFunction.TimerAction.REARM,
                    OtaStatusWaveFunction.timerAction(stage(new Recording()), c, CID, CID + "#1"));
        }
    }

    @Test
    public void anOlderOpenAfterANewerOneDoesNotReplaceIt() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, WaveInput, Control, ControlOut> h = harness()) {
            h.processElement2(new StreamRecord<>(halt(T0 + 200L)));
            h.processElement2(new StreamRecord<>(open(T0 + 500L)));
            h.processElement2(new StreamRecord<>(open(T0 + 100L))); // replayed, older
            ReadOnlyBroadcastState<String, Control> c = control(h);
            assertEquals(T0 + 500L, c.get(CID + "#1#OPEN").issuedAtMs);
            WaveStage s = haltedStage(T0 + 200L);
            // Newest open (500) is after the halt (200): the stage's own halt is cleared and the wave evaluated.
            assertEquals(OtaStatusWaveFunction.TimerAction.EVALUATE,
                    OtaStatusWaveFunction.timerAction(s, c, CID, CID + "#1"));
            assertFalse("onReopened follows the newest OPEN", s.isHalted());
            assertEquals(T0 + 500L, s.reopenedAtMs);
        }
    }
}
