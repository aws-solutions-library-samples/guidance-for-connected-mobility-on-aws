// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertTrue;

import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.atomic.AtomicLong;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import org.junit.Test;

import com.cms.telemetry.ota.OtaStatusProcessor.CampaignTableWriter;
import com.cms.telemetry.ota.OtaStatusProcessor.Hold;
import com.cms.telemetry.ota.OtaStatusProcessor.Outputs;
import com.cms.telemetry.ota.OtaStatusProcessor.ReadyEvidence;
import com.cms.telemetry.ota.OtaStatusProcessor.SeqDecision;
import com.cms.telemetry.ota.OtaStatusProcessor.Thresholds;
import com.cms.telemetry.ota.OtaStatusProcessor.VinStatusStage;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveHalted;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveStage;
import com.meridian.ota.v1.OtaState;
import com.meridian.ota.v1.OtaStatus;

import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemRequest;

/** OtaStatusProcessor (SDV OTA v1a D7, D28 W1, D29, "Flink apps"). Red until T5.5. */
public class OtaStatusProcessorTest {

    private static final String TABLE = "cms-staging-ota-campaigns";
    private static final long T0 = 1_765_000_000_000L;
    private static final long WINDOW = 15 * 60_000L;
    private static final long SLIDE = 60_000L;

    static final class RecordingOutputs implements Outputs {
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

    private static OtaStatus status(String offerId, long seq) {
        return OtaStatus.newBuilder().setOfferId(offerId).setCampaignId("camp-1")
                .setState(OtaState.OTA_STATE_DOWNLOADING).setSeq(seq).setCarTimeMs(T0).build();
    }

    // ------------------------------------------------------------------ seq

    @Test
    public void duplicateSeqIsDropped() {
        VinStatusStage s = new VinStatusStage();
        assertEquals(SeqDecision.APPLY, s.onStatus(status("offer-1", 1)));
        assertEquals(SeqDecision.DROP_DUPLICATE, s.onStatus(status("offer-1", 1)));
    }

    @Test
    public void outOfOrderSeqIsDroppedAndSeqIsPerOffer() {
        VinStatusStage s = new VinStatusStage();
        assertEquals(SeqDecision.APPLY, s.onStatus(status("offer-1", 1)));
        assertEquals(SeqDecision.APPLY, s.onStatus(status("offer-1", 3)));
        assertEquals(SeqDecision.DROP_OUT_OF_ORDER, s.onStatus(status("offer-1", 2)));
        // Another offer's seq starts on its own.
        assertEquals(SeqDecision.APPLY, s.onStatus(status("offer-2", 1)));
    }

    // ------------------------------------------------------------ halt path

    private static WaveStage waveWithFailures(RecordingOutputs out, int failed) {
        WaveStage w = new WaveStage("camp-1", 1, new Thresholds(0.2, 0.05, WINDOW, SLIDE),
                new CampaignTableWriter(TABLE), out);
        for (int i = 0; i < 10; i++) {
            String vin = String.format("MRDN%013d", i);
            w.onAdmitted(vin);
            // 0..failed-1 FAILED, then INSTALLED up to 5, 6..8 DOWNLOADING (holdable), 9 ACTIVATING (past the hold point).
            OtaState st = i < failed ? OtaState.OTA_STATE_FAILED
                    : i < 6 ? OtaState.OTA_STATE_INSTALLED
                    : i < 9 ? OtaState.OTA_STATE_DOWNLOADING : OtaState.OTA_STATE_ACTIVATING;
            w.onCarState(vin, st, T0 + i * 1_000L);
        }
        return w;
    }

    @Test
    public void crossingTheFailureThresholdWritesHaltedConditionalOnRunning() {
        AtomicLong clock = new AtomicLong(T0 + WINDOW);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        RecordingOutputs out = new RecordingOutputs();
        WaveStage w = waveWithFailures(out, 3);
        assertTrue(w.evaluate(ddb, T0 + WINDOW, clock::get));
        assertEquals(1, ddb.writes.size());
        UpdateItemRequest r = ddb.writes.get(0).request;
        assertEquals(TABLE, r.tableName());
        assertEquals("HALTED", statusSetTo(r));
        assertEquals("halt is conditional on RUNNING", "RUNNING", statusConditionValue(r));
    }

    @Test
    public void belowTheThresholdNothingIsWritten() {
        AtomicLong clock = new AtomicLong(T0 + WINDOW);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        RecordingOutputs out = new RecordingOutputs();
        WaveStage w = waveWithFailures(out, 1);
        assertFalse(w.evaluate(ddb, T0 + WINDOW, clock::get));
        assertTrue(ddb.attempted.isEmpty());
        assertTrue(out.halted.isEmpty());
        assertTrue(out.holds.isEmpty());
    }

    @Test
    public void aHaltEmitsWaveHaltedAndHoldsAfterTheWriteCommits() {
        AtomicLong clock = new AtomicLong(T0 + WINDOW);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        RecordingOutputs out = new RecordingOutputs();
        WaveStage w = waveWithFailures(out, 3);
        long now = T0 + WINDOW;
        assertTrue(w.evaluate(ddb, now, clock::get));
        assertEquals(1, out.halted.size());
        WaveHalted h = out.halted.get(0);
        assertEquals("camp-1", h.campaignId);
        assertEquals(1, h.wave);
        assertEquals(now, h.decidedAtMs);
        long committedAt = ddb.writes.get(0).committedAtMs;
        assertFalse("HOLDs go to admitted cars not yet activating", out.holds.isEmpty());
        for (Hold hold : out.holds) {
            assertTrue("D29: HOLD issuedAtMs " + hold.issuedAtMs + " must be after the halt write at " + committedAt,
                    hold.issuedAtMs > committedAt);
        }
        Set<String> held = new HashSet<>();
        out.holds.forEach(x -> held.add(x.vin));
        Set<String> expected = new HashSet<>();
        for (int i = 6; i < 9; i++) {
            expected.add(String.format("MRDN%013d", i));
        }
        assertEquals("HOLD only admitted cars that have not started activation", expected, held);
    }

    @Test
    public void aFailedHaltConditionEmitsNothing() {
        AtomicLong clock = new AtomicLong(T0 + WINDOW);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        ddb.conditionFails = true;
        RecordingOutputs out = new RecordingOutputs();
        WaveStage w = waveWithFailures(out, 3);
        assertFalse(w.evaluate(ddb, T0 + WINDOW, clock::get));
        assertEquals(1, ddb.attempted.size());
        assertTrue(out.halted.isEmpty());
        assertTrue(out.holds.isEmpty());
    }

    @Test
    public void theProcessorNeverWritesRunning() {
        AtomicLong clock = new AtomicLong(T0 + WINDOW);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        CampaignTableWriter writer = new CampaignTableWriter(TABLE);
        writer.writeHalt(ddb, "camp-1", 1, T0, "FAILURE_RATE");
        writer.writeWaveReady(ddb, "camp-1", 2, new ReadyEvidence(100, 0.01, 0, T0), T0 + 1);
        waveWithFailures(new RecordingOutputs(), 3).evaluate(ddb, T0 + WINDOW, clock::get);
        assertFalse(ddb.attempted.isEmpty());
        for (UpdateItemRequest r : ddb.attempted) {
            String set = statusSetTo(r);
            assertTrue("status written as " + set + " in " + r.updateExpression(), set == null || set.equals("HALTED"));
            assertEquals("every write is conditional on RUNNING: " + r.conditionExpression(), "RUNNING",
                    statusConditionValue(r));
            long runningValues = r.expressionAttributeValues().values().stream()
                    .filter(v -> "RUNNING".equals(v.s())).count();
            assertEquals("RUNNING appears only in the condition: " + r.expressionAttributeValues(), 1L, runningValues);
        }
    }

    // ---------------------------------------------------------- WAVE_READY

    @Test
    public void waveReadyIsAConditionalAttributeWithEvidence() {
        FakeCampaignTable ddb = new FakeCampaignTable(new AtomicLong(T0));
        ReadyEvidence ev = new ReadyEvidence(480, 0.0125, 1, T0 + 60_000);
        assertTrue(new CampaignTableWriter(TABLE).writeWaveReady(ddb, "camp-1", 2, ev, T0 + 60_000));
        assertEquals(1, ddb.writes.size());
        UpdateItemRequest r = ddb.writes.get(0).request;
        String ph = placeholderFor(r, "WAVE_READY#2");
        assertNotNull("WAVE_READY#2 named in " + r.expressionAttributeNames(), ph);
        assertTrue(r.updateExpression(), r.updateExpression().contains(ph));
        assertTrue("written once: " + r.conditionExpression(),
                r.conditionExpression().contains("attribute_not_exists(" + ph + ")"));
        assertEquals("RUNNING", statusConditionValue(r));
        Matcher m = Pattern.compile(Pattern.quote(ph) + "\\s*=\\s*(:\\w+)").matcher(r.updateExpression());
        assertTrue(m.find());
        Map<String, AttributeValue> evidence = r.expressionAttributeValues().get(m.group(1)).m();
        assertEquals("480", evidence.get("terminalCount").n());
        assertEquals(0.0125, Double.parseDouble(evidence.get("failureRate").n()), 1e-9);
        assertEquals("1", evidence.get("criticalEventCount").n());
        assertEquals(Long.toString(T0 + 60_000), evidence.get("watchWindowEndMs").n());
    }

    @Test
    public void waveReadyIsNotWrittenBeforeTheWatchWindowEnds() {
        FakeCampaignTable ddb = new FakeCampaignTable(new AtomicLong(T0));
        ReadyEvidence ev = new ReadyEvidence(480, 0.0, 0, T0 + 60_000);
        assertFalse(new CampaignTableWriter(TABLE).writeWaveReady(ddb, "camp-1", 2, ev, T0 + 59_999));
        assertTrue(ddb.attempted.isEmpty());
    }

    // ------------------------------------------------------------- helpers

    private static String placeholderFor(UpdateItemRequest r, String attribute) {
        for (Map.Entry<String, String> e : r.expressionAttributeNames().entrySet()) {
            if (attribute.equals(e.getValue())) {
                return e.getKey();
            }
        }
        return null;
    }

    /** Value the update's SET clause gives {@code status}, or null if it doesn't set it. */
    private static String statusSetTo(UpdateItemRequest r) {
        String ph = placeholderFor(r, "status");
        if (ph == null || r.updateExpression() == null) {
            return null;
        }
        Matcher m = Pattern.compile(Pattern.quote(ph) + "\\s*=\\s*(:\\w+)").matcher(r.updateExpression());
        return m.find() ? r.expressionAttributeValues().get(m.group(1)).s() : null;
    }

    /** Value the condition requires {@code status} to equal, or null. */
    private static String statusConditionValue(UpdateItemRequest r) {
        String ph = placeholderFor(r, "status");
        if (ph == null || r.conditionExpression() == null) {
            return null;
        }
        Matcher m = Pattern.compile(Pattern.quote(ph) + "\\s*=\\s*(:\\w+)").matcher(r.conditionExpression());
        return m.find() ? r.expressionAttributeValues().get(m.group(1)).s() : null;
    }
}
