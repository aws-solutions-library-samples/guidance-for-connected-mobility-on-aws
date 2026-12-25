// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicLong;

import org.apache.flink.api.common.state.ReadOnlyBroadcastState;
import org.junit.Test;

import com.cms.telemetry.ota.OtaStatusProcessor.CampaignTableWriter;
import com.cms.telemetry.ota.OtaStatusProcessor.Hold;
import com.cms.telemetry.ota.OtaStatusProcessor.Outputs;
import com.cms.telemetry.ota.OtaStatusProcessor.Thresholds;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveHalted;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveStage;
import com.cms.telemetry.ota.OtaStatusWaveFunction.TimerAction;
import com.cms.telemetry.ota.OtaSyncRecords.Control;
import com.meridian.ota.v1.OtaState;

import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemRequest;

/**
 * T5.5e: a wave resumed by a newer {@code WaveOpened} (D30, strictly newer than the halt's {@code holdIssuedAtMs}) is
 * re-evaluated on evidence after the reopen and can get {@code WAVE_READY#<n+1>}; a ready attempt refused because the row
 * is not RUNNING is retried.
 */
public class OtaStatusResumeTest {

    private static final String TABLE = "cms-staging-ota-campaigns";
    private static final long T0 = 1_765_000_000_000L;
    private static final long WINDOW = 15 * 60_000L;
    private static final long SLIDE = 60_000L;
    private static final long WATCH = 60_000L;
    private static final int CARS = 10;

    static final class Recording implements Outputs {
        private static final long serialVersionUID = 1L;
        final List<WaveHalted> halted = new ArrayList<>();
        final List<Hold> holds = new ArrayList<>();

        @Override
        public void waveHalted(WaveHalted record) {
            halted.add(record);
        }

        @Override
        public void hold(Hold hold) {
            holds.add(hold);
        }
    }

    /** Broadcast-state fake over a map (read-only view the timer sees). */
    static final class ControlState implements ReadOnlyBroadcastState<String, Control> {
        final Map<String, Control> m = new HashMap<>();

        void put(Control c) {
            m.put(c.key(), c);
        }

        @Override
        public Control get(String key) {
            return m.get(key);
        }

        @Override
        public boolean contains(String key) {
            return m.containsKey(key);
        }

        @Override
        public Iterable<Map.Entry<String, Control>> immutableEntries() {
            return m.entrySet();
        }

        @Override
        public void clear() {
            m.clear();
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

    private static FakeCampaignTable table(AtomicLong clock, String status) {
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        ddb.row.put("status", str(status));
        ddb.row.put("thresholds", AttributeValue.builder().m(Map.of(
                "maxFailureRate", num("0.2"),
                "maxCriticalEvents", num("0"),
                "minTerminal", num("1"))).build());
        ddb.row.put("watchWindowMs", num(Long.toString(WATCH)));
        return ddb;
    }

    private static WaveStage stage(Outputs out) {
        WaveStage w = new WaveStage("camp-1", 1, new Thresholds(0.2, 0.05, WINDOW, SLIDE), new CampaignTableWriter(TABLE),
                out);
        w.attachMembers((cid, wave, nowMs) -> CARS); // 5S T1: the wave is signed over CARS cars
        return w;
    }

    private static int count(FakeCampaignTable ddb, String attributePrefix, boolean committedOnly) {
        int n = 0;
        List<UpdateItemRequest> rs = new ArrayList<>();
        if (committedOnly) {
            for (FakeCampaignTable.Write w : ddb.writes) {
                rs.add(w.request);
            }
        } else {
            rs.addAll(ddb.attempted);
        }
        for (UpdateItemRequest r : rs) {
            for (String name : r.expressionAttributeNames().values()) {
                if (name.startsWith(attributePrefix)) {
                    n++;
                }
            }
        }
        return n;
    }

    private static int haltWrites(FakeCampaignTable ddb) {
        return count(ddb, "haltHistory", false);
    }

    private static int readyAttempts(FakeCampaignTable ddb) {
        return count(ddb, "WAVE_READY#2", false);
    }

    private static int readyWritten(FakeCampaignTable ddb) {
        return count(ddb, "WAVE_READY#2", true);
    }

    /** Ten admitted cars: two FAILED at T0, the rest waiting (STAGED); evaluated at T0 + SLIDE, which halts. */
    private static WaveHalted systemHalt(WaveStage w, FakeCampaignTable ddb, AtomicLong clock, Recording out) {
        for (int i = 0; i < CARS; i++) {
            w.onAdmitted(vin(i));
            w.onCarState(vin(i), i < 2 ? OtaState.OTA_STATE_FAILED : OtaState.OTA_STATE_STAGED, T0 + i);
        }
        clock.set(T0 + SLIDE);
        assertTrue(w.evaluate(ddb, T0 + SLIDE, clock::get));
        assertTrue(w.isHalted());
        assertEquals(1, haltWrites(ddb));
        return out.halted.get(out.halted.size() - 1);
    }

    @Test
    public void aSystemHaltClearedByANewerOpenDoesNotReHaltOnItsOwnEvidenceAndThenGetsWaveReady() {
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = table(clock, "RUNNING");
        Recording out = new Recording();
        WaveStage w = stage(out);
        WaveHalted halt = systemHalt(w, ddb, clock, out);
        long reopen = halt.holdIssuedAtMs + 1_000L;

        w.onReopened(reopen);
        assertFalse(w.isHalted());
        assertFalse(w.haltUnconfirmed());

        // The two pre-halt failures are still inside the 15-minute window.
        clock.set(T0 + 2 * SLIDE);
        assertFalse("the halt's own evidence does not re-halt", w.evaluate(ddb, T0 + 2 * SLIDE, clock::get));
        assertEquals("no second halt write", 1, haltWrites(ddb));

        long installedAt = reopen + 5_000L;
        for (int i = 2; i < CARS; i++) {
            w.onCarState(vin(i), OtaState.OTA_STATE_INSTALLED, installedAt);
        }
        long due = installedAt + WATCH;
        clock.set(due + 1);
        assertFalse(w.evaluate(ddb, due, clock::get));
        assertFalse(w.isHalted());
        assertEquals("WAVE_READY#2 written after the resume (whole wave: 2 failed of 10)", 1, readyWritten(ddb));
        assertEquals(1, haltWrites(ddb));
    }

    @Test
    public void anOpenAsOldAsTheHaltDoesNotClearIt() {
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = table(clock, "RUNNING");
        Recording out = new Recording();
        WaveStage w = stage(out);
        WaveHalted halt = systemHalt(w, ddb, clock, out);

        w.onReopened(halt.holdIssuedAtMs);
        assertTrue("equal issuedAtMs does not clear the halt", w.isHalted());
        w.onReopened(halt.holdIssuedAtMs - 1);
        assertTrue(w.isHalted());
        int published = out.halted.size();
        assertTrue("still republishes the same halt", w.evaluate(ddb, T0 + 2 * SLIDE, clock::get));
        assertEquals(published + 1, out.halted.size());
        assertEquals(halt.holdIssuedAtMs, out.halted.get(published).holdIssuedAtMs);
    }

    @Test
    public void aReadyAttemptRefusedByAnOperatorHaltIsRetriedAfterTheResume() {
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = table(clock, "HALTED"); // operator halt: not RUNNING, no WAVE_READY#2
        ddb.conditionFails = true;
        WaveStage w = stage(new Recording());
        for (int i = 0; i < CARS; i++) {
            w.onAdmitted(vin(i));
            w.onCarState(vin(i), OtaState.OTA_STATE_INSTALLED, T0 + i);
        }
        long due = T0 + CARS + WATCH;
        clock.set(due);
        w.evaluate(ddb, due, clock::get);
        assertEquals(1, readyAttempts(ddb));
        assertEquals(0, readyWritten(ddb));

        // Resume: the row is RUNNING again and a newer WaveOpened arrives.
        ddb.conditionFails = false;
        ddb.row.put("status", str("RUNNING"));
        w.onReopened(due + 10);
        clock.set(due + SLIDE);
        w.evaluate(ddb, due + SLIDE, clock::get);
        assertEquals("the next due slide writes it", 1, readyWritten(ddb));
        assertEquals(2, readyAttempts(ddb));
    }

    @Test
    public void aReadyAttemptThatFindsTheAttributeIsNotRetried() {
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = table(clock, "RUNNING");
        ddb.row.put("WAVE_READY#2", AttributeValue.builder().m(Map.of("terminalCount", num("10"))).build());
        ddb.conditionFails = true;
        WaveStage w = stage(new Recording());
        for (int i = 0; i < CARS; i++) {
            w.onAdmitted(vin(i));
            w.onCarState(vin(i), OtaState.OTA_STATE_INSTALLED, T0 + i);
        }
        long due = T0 + CARS + WATCH;
        clock.set(due + 3 * SLIDE);
        w.evaluate(ddb, due, clock::get);
        w.evaluate(ddb, due + SLIDE, clock::get);
        w.evaluate(ddb, due + 2 * SLIDE, clock::get);
        assertEquals("EXISTS ends the attempts", 1, readyAttempts(ddb));
    }

    @Test
    public void newFailuresAfterTheReopenHaltAgainWithANewerHold() {
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = table(clock, "RUNNING");
        Recording out = new Recording();
        WaveStage w = stage(out);
        WaveHalted halt = systemHalt(w, ddb, clock, out);
        long reopen = halt.holdIssuedAtMs + 1_000L;
        w.onReopened(reopen);

        for (int i = 2; i < 5; i++) {
            w.onCarState(vin(i), OtaState.OTA_STATE_FAILED, reopen + i);
        }
        clock.set(reopen + SLIDE);
        assertTrue(w.evaluate(ddb, reopen + SLIDE, clock::get));
        assertTrue(w.isHalted());
        assertEquals(2, haltWrites(ddb));
        WaveHalted second = out.halted.get(out.halted.size() - 1);
        assertTrue("hold newer than the reopen", second.holdIssuedAtMs > reopen);

        w.onReopened(reopen);
        assertTrue("the older reopen does not clear the new halt", w.isHalted());
    }

    @Test
    public void aWaveClosedOnControlKeepsItsTimerAndAResumeEvaluatesIt() throws Exception {
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = table(clock, "RUNNING");
        Recording out = new Recording();
        WaveStage w = stage(out);
        WaveHalted halt = systemHalt(w, ddb, clock, out);
        ControlState control = new ControlState();
        control.put(new Control(Control.WAVE_OPENED, "camp-1", 1, T0 - 1_000L, 0L, 0L, "sig"));
        control.put(new Control(Control.WAVE_HALTED, "camp-1", 1, 0L, halt.decidedAtMs, halt.holdIssuedAtMs, null));

        assertEquals("halted, read back, not reopened: re-arm without evaluating", TimerAction.REARM,
                OtaStatusWaveFunction.timerAction(w, control, "camp-1", "camp-1#1"));
        assertFalse(w.haltUnconfirmed());
        assertTrue(w.isHalted());

        control.put(new Control(Control.WAVE_OPENED, "camp-1", 1, halt.holdIssuedAtMs + 1, 0L, 0L, "sig"));
        assertEquals(TimerAction.EVALUATE, OtaStatusWaveFunction.timerAction(w, control, "camp-1", "camp-1#1"));
        assertFalse("the newer WaveOpened cleared the stage's halt", w.isHalted());

        control.put(new Control(Control.CAMPAIGN_CANCELLED, "camp-1", -1, halt.holdIssuedAtMs + 2, 0L, 0L, null));
        assertEquals(TimerAction.STOP, OtaStatusWaveFunction.timerAction(w, control, "camp-1", "camp-1#1"));
    }
}
