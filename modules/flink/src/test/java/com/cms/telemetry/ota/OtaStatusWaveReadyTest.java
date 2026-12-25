// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicLong;

import org.junit.Test;

import com.cms.telemetry.ota.OtaStatusProcessor.CampaignTableWriter;
import com.cms.telemetry.ota.OtaStatusProcessor.Thresholds;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveHalted;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveStage;
import com.cms.telemetry.ota.OtaStatusRecords.ControlOut;
import com.cms.telemetry.ota.OtaSyncRecords.Control;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.meridian.ota.v1.OtaState;

import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemRequest;

/**
 * F3c: after the conditional {@code WAVE_READY#<n>} write returns WRITTEN or EXISTS, the wave stage publishes one
 * {@code WaveReady} to {@code ota-control} keyed {@code <campaignId>#<n>#READY}, where n is the wave to open (the
 * finished wave + 1, the key {@code services/ota/control.py} reads). None when the row is not RUNNING, none for the
 * last wave, and one more after a reopen.
 */
public class OtaStatusWaveReadyTest {

    private static final String TABLE = "cms-staging-ota-campaigns";
    private static final String CID = "camp-1";
    private static final long T0 = 1_765_000_000_000L;
    private static final long WINDOW = 15 * 60_000L;
    private static final long SLIDE = 60_000L;
    private static final long WATCH = 60_000L;
    private static final int CARS = 10;
    private static final ObjectMapper MAPPER = new ObjectMapper();

    private static String vin(int i) {
        return String.format("MRDN%013d", i);
    }

    private static AttributeValue num(String v) {
        return AttributeValue.builder().n(v).build();
    }

    private static AttributeValue str(String v) {
        return AttributeValue.builder().s(v).build();
    }

    /** A campaign row with {@code waveCount} waves. */
    private static FakeCampaignTable table(AtomicLong clock, String status, int waveCount) {
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        ddb.row.put("status", str(status));
        ddb.row.put("thresholds", AttributeValue.builder().m(Map.of(
                "maxFailureRate", num("0.2"),
                "maxCriticalEvents", num("0"),
                "minTerminal", num("1"))).build());
        ddb.row.put("watchWindowMs", num(Long.toString(WATCH)));
        List<AttributeValue> waves = new ArrayList<>();
        for (int n = 1; n <= waveCount; n++) {
            waves.add(AttributeValue.builder().m(Map.of("wave", num(Integer.toString(n)), "size",
                    num(Integer.toString(CARS)))).build());
        }
        ddb.row.put("waves", AttributeValue.builder().l(waves).build());
        return ddb;
    }

    /** A stage for {@code wave} with every car installed; returns the time its watch window has ended. */
    private static long healthyStage(WaveStage w) {
        for (int i = 0; i < CARS; i++) {
            w.onAdmitted(vin(i));
            w.onCarState(vin(i), OtaState.OTA_STATE_INSTALLED, T0 + i);
        }
        return T0 + CARS + WATCH;
    }

    private static WaveStage stage(int wave) {
        WaveStage w = new WaveStage(CID, wave, new Thresholds(0.2, 0.05, WINDOW, SLIDE), new CampaignTableWriter(TABLE),
                OtaStatusWaveFunction.BufferedOutputs.INSTANCE);
        w.attachMembers((cid, n, nowMs) -> CARS); // 5S T1: the wave is signed over CARS cars
        return w;
    }

    private static int readyAttempts(FakeCampaignTable ddb, int wave) {
        int n = 0;
        for (UpdateItemRequest r : ddb.attempted) {
            if (r.expressionAttributeNames().containsValue("WAVE_READY#" + wave)) {
                n++;
            }
        }
        return n;
    }

    private static void assertReady(ControlOut out, int waveToOpen, long readyAtMs) throws Exception {
        assertNotNull("one WaveReady published", out);
        assertEquals("key names the wave to open", CID + "#" + waveToOpen + "#READY", out.key);
        JsonNode j = MAPPER.readTree(out.json);
        assertEquals(CID, j.path("campaignId").asText());
        assertEquals(waveToOpen, j.path("wave").asInt());
        assertEquals(readyAtMs, j.path("readyAtMs").asLong());
        Control back = OtaSyncRecords.parseControl(out.json);
        assertNotNull("the value parses as a WaveReady control record", back);
        assertEquals(Control.WAVE_READY, back.type);
        assertEquals("the record's own key matches the published key", out.key, back.key());
    }

    @Test
    public void aWrittenReadyPublishesOneWaveReadyForTheNextWave() throws Exception {
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = table(clock, "RUNNING", 3);
        WaveStage w = stage(1);
        long due = healthyStage(w);
        clock.set(due + 5);
        ControlOut first = OtaStatusWaveFunction.evaluate(w, ddb, due, clock::get);
        assertEquals("the attribute was written", 1, ddb.writes.size());
        assertReady(first, 2, due + 5);
        assertNull("not republished on the next slide", OtaStatusWaveFunction.evaluate(w, ddb, due + SLIDE, clock::get));
        assertNull(OtaStatusWaveFunction.evaluate(w, ddb, due + 2 * SLIDE, clock::get));
        assertEquals(1, readyAttempts(ddb, 2));
    }

    @Test
    public void anExistingReadyAttributePublishesOneWaveReady() throws Exception {
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = table(clock, "RUNNING", 3);
        ddb.row.put("WAVE_READY#2", AttributeValue.builder().m(Map.of("terminalCount", num("10"))).build());
        ddb.conditionFails = true;
        WaveStage w = stage(1);
        long due = healthyStage(w);
        clock.set(due);
        ControlOut first = OtaStatusWaveFunction.evaluate(w, ddb, due, clock::get);
        assertEquals("nothing committed: the attribute was already there", 0, ddb.writes.size());
        assertReady(first, 2, due);
        assertNull(OtaStatusWaveFunction.evaluate(w, ddb, due + SLIDE, clock::get));
    }

    @Test
    public void aReadyRefusedBecauseTheRowIsNotRunningPublishesNothing() {
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = table(clock, "HALTED", 3); // operator halt, no WAVE_READY#2
        ddb.conditionFails = true;
        WaveStage w = stage(1);
        long due = healthyStage(w);
        clock.set(due);
        assertNull(OtaStatusWaveFunction.evaluate(w, ddb, due, clock::get));
        assertNull(OtaStatusWaveFunction.evaluate(w, ddb, due + SLIDE, clock::get));
        assertEquals("retried every slide", 2, readyAttempts(ddb, 2));
    }

    @Test
    public void theLastWavePublishesNoWaveReady() {
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = table(clock, "RUNNING", 2);
        WaveStage w = stage(2);
        long due = healthyStage(w);
        clock.set(due);
        assertNull("no wave 3 to open", OtaStatusWaveFunction.evaluate(w, ddb, due, clock::get));
        assertNull(OtaStatusWaveFunction.evaluate(w, ddb, due + SLIDE, clock::get));
        assertEquals("attempted once, not retried", 1, readyAttempts(ddb, 3));
    }

    @Test
    public void aReopenThenReadyPublishesASecondWaveReady() throws Exception {
        AtomicLong clock = new AtomicLong(T0);
        FakeCampaignTable ddb = table(clock, "RUNNING", 3);
        WaveStage w = stage(1);
        long due = healthyStage(w);
        clock.set(due);
        assertReady(OtaStatusWaveFunction.evaluate(w, ddb, due, clock::get), 2, due);

        // A halt of this wave (held by the stage), then a newer WaveOpened clears it and the ready attempt with it.
        long holdIssued = due + 100L;
        w.halted = true;
        w.haltRecord = new WaveHalted(CID, 1, due + 50L, "CRITICAL_EVENT_RATE", holdIssued);
        w.haltHoldVins = new ArrayList<>();
        w.confirmHaltPublished(holdIssued);
        w.onReopened(holdIssued + 1L);

        // The attribute is already on the row: the retry finds it (EXISTS) and publishes the wake-up again.
        ddb.row.put("WAVE_READY#2", AttributeValue.builder().m(Map.of("terminalCount", num("10"))).build());
        ddb.conditionFails = true;
        long later = due + 2 * SLIDE;
        clock.set(later);
        assertReady(OtaStatusWaveFunction.evaluate(w, ddb, later, clock::get), 2, later);
        assertNull(OtaStatusWaveFunction.evaluate(w, ddb, later + SLIDE, clock::get));
    }
}
