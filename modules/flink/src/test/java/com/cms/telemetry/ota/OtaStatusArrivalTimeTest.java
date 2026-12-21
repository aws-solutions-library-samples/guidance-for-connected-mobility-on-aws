// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import java.lang.reflect.Field;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.concurrent.atomic.AtomicLong;

import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
import org.apache.flink.streaming.api.operators.co.CoBroadcastWithKeyedOperator;
import org.apache.flink.streaming.runtime.streamrecord.StreamRecord;
import org.apache.flink.streaming.util.KeyedTwoInputStreamOperatorTestHarness;
import org.junit.Test;

import com.cms.telemetry.ota.OtaStatusProcessor.Thresholds;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveStage;
import com.cms.telemetry.ota.OtaStatusRecords.ControlOut;
import com.cms.telemetry.ota.OtaStatusRecords.WaveInput;
import com.cms.telemetry.ota.OtaSyncRecords.Control;
import com.meridian.ota.v1.OtaState;

import software.amazon.awssdk.services.dynamodb.DynamoDbClient;

/**
 * Group 5 review cycle 2 (flink-status W1, W3) with the DEFAULT thresholds (15-minute window, 1-minute slide,
 * 30-minute stall and restore grace): evidence read after downtime counts by its arrival time, not its Kafka time, and
 * the restore grace suppresses stall judgement only, never a failure-rate halt.
 */
public class OtaStatusArrivalTimeTest {

    private static final String CID = "camp-1";
    private static final long T0 = 1_765_000_000_000L;
    private static final long MIN = 60_000L;
    private static final long WINDOW = OtaStatusProcessor.DEFAULT_WINDOW_MS;
    private static final long SLIDE = OtaStatusProcessor.DEFAULT_SLIDE_MS;
    private static final long STALL = OtaStatusProcessor.DEFAULT_STALL_MS;

    private static String vin(int i) {
        return String.format("MRDN%013d", i);
    }

    private static Thresholds thresholds() {
        return new Thresholds(0.2, 0.05, WINDOW, SLIDE);
    }

    private static final class WaveHarness {
        final OtaStatusWaveFunction fn = new OtaStatusWaveFunction("ota-campaigns", "us-west-2", thresholds());
        final KeyedTwoInputStreamOperatorTestHarness<String, WaveInput, Control, ControlOut> h;
        FakeCampaignTable ddb;

        WaveHarness() throws Exception {
            h = new KeyedTwoInputStreamOperatorTestHarness<>(
                    new CoBroadcastWithKeyedOperator<>(fn, Collections.singletonList(OtaStatusWaveFunction.CONTROL)),
                    new OtaStatusProcessor.WaveKey(), null, Types.STRING);
        }

        /** Swaps the function's DynamoDB client (built in open()) for the offline campaign-table fake. */
        void fakeDdb(long nowMs) throws Exception {
            ddb = new FakeCampaignTable(new AtomicLong(nowMs));
            Field f = OtaStatusWaveFunction.class.getDeclaredField("ddb");
            f.setAccessible(true);
            ((DynamoDbClient) f.get(fn)).close();
            f.set(fn, ddb);
        }

        void status(int car, OtaState st, long kafkaMs) throws Exception {
            h.processElement1(new StreamRecord<>(new WaveInput(CID, 1, vin(car), st, kafkaMs)));
        }

        WaveStage stage() throws Exception {
            return SavepointScenarios.value(h, CID + "#1", OtaStatusWaveFunction.STAGE);
        }

        List<String> haltedRecords() {
            List<String> out = new ArrayList<>();
            for (Object o : h.getOutput()) {
                if (o instanceof StreamRecord) {
                    String json = ((ControlOut) ((StreamRecord<?>) o).getValue()).json;
                    if (json.contains("\"" + Control.WAVE_HALTED + "\"")) {
                        out.add(json);
                    }
                }
            }
            return out;
        }
    }

    /** Restores {@code state} into an operator opened at processing time {@code openedAtMs}; drains the catch-up. */
    private static WaveHarness restoredAt(OperatorSubtaskState state, long openedAtMs) throws Exception {
        WaveHarness w = new WaveHarness();
        w.h.setup();
        w.h.setProcessingTime(openedAtMs);
        w.h.initializeState(state);
        w.h.open();
        w.fakeDdb(openedAtMs);
        // The restored tick and its catch-up chain fire before any backlog record is read.
        w.h.setProcessingTime(openedAtMs + 1);
        return w;
    }

    // ------------------------------------------------- W1 + W3: a failure-rate halt inside the restore grace

    /** Ten admitted cars DOWNLOADING since record time T0, snapshotted at processing time T0. */
    private static OperatorSubtaskState tenDownloadingCars() throws Exception {
        WaveHarness w = new WaveHarness();
        try {
            w.h.open();
            w.h.setProcessingTime(T0);
            w.fakeDdb(T0);
            for (int i = 0; i < 10; i++) {
                w.status(i, OtaState.OTA_STATE_DOWNLOADING, T0);
            }
            return w.h.snapshot(1L, T0);
        } finally {
            w.h.close();
        }
    }

    @Test
    public void failedRecordsOlderThanOneWindowByKafkaTimeHaltWithinOneSlideOfTheRestoreInsideTheGrace()
            throws Exception {
        long restoredAt = T0 + 20 * MIN; // down 20 minutes: longer than the window, shorter than the grace
        WaveHarness w = restoredAt(tenDownloadingCars(), restoredAt);
        try {
            assertTrue("no halt before the backlog is read", w.haltedRecords().isEmpty());
            // Backlog: 5 of the 10 cars reported FAILED during the downtime, 18 minutes before the restore.
            long kafkaMs = T0 + 2 * MIN;
            assertTrue("the records are older than one window", restoredAt - kafkaMs > WINDOW);
            for (int i = 0; i < 5; i++) {
                w.status(i, OtaState.OTA_STATE_FAILED, kafkaMs);
            }
            long oneSlideLater = restoredAt + SLIDE + 1;
            assertTrue("still inside the restore grace", oneSlideLater < restoredAt + STALL);
            w.h.setProcessingTime(oneSlideLater);
            assertTrue("the failure rate halts the wave within one slide", w.stage().isHalted());
            assertFalse("the halt was written", w.ddb.attempted.isEmpty());
            List<String> halted = w.haltedRecords();
            assertEquals("one WaveHalted published", 1, halted.size());
            assertTrue(halted.get(0), halted.get(0).contains("FAILURE_RATE"));
        } finally {
            w.h.close();
        }
    }

    // ------------------------------------------------- W3: a car stalled before the restore, during the grace

    /**
     * Car 0 DOWNLOADING since T0 and judged stalled at T0 + 30 min; cars 1..5 INSTALLED at T0 + 20 min, so the
     * stall alone (1 failed of 6 terminal) stays under the 0.2 rate. Snapshotted at T0 + 31 min.
     */
    private static OperatorSubtaskState aStalledCar() throws Exception {
        WaveHarness w = new WaveHarness();
        try {
            w.h.open();
            w.h.setProcessingTime(T0);
            w.fakeDdb(T0);
            w.status(0, OtaState.OTA_STATE_DOWNLOADING, T0);
            w.h.setProcessingTime(T0 + 20 * MIN);
            for (int i = 1; i <= 5; i++) {
                w.status(i, OtaState.OTA_STATE_INSTALLED, T0 + 20 * MIN);
            }
            w.h.setProcessingTime(T0 + 31 * MIN);
            WaveStage s = w.stage();
            assertEquals("car 0 is stalled before the snapshot", List.of(vin(0)), List.copyOf(s.stalled));
            assertFalse("one stall in six terminal does not halt", s.isHalted());
            return w.h.snapshot(1L, T0 + 31 * MIN);
        } finally {
            w.h.close();
        }
    }

    @Test
    public void aCarStalledBeforeTheRestoreIsKeptButNotCountedDuringTheGrace() throws Exception {
        long restoredAt = T0 + 40 * MIN;
        WaveHarness w = restoredAt(aStalledCar(), restoredAt);
        try {
            // Inside the grace, the installs have left the window: counting the stall would be 1 failed of 1.
            w.h.setProcessingTime(restoredAt + 5 * MIN);
            WaveStage s = w.stage();
            assertEquals("the stalled car is not removed during the grace", List.of(vin(0)),
                    List.copyOf(s.stalled));
            assertFalse("nor counted: no halt during the grace", s.isHalted());
            assertTrue("no halt write", w.ddb.attempted.isEmpty());
            assertTrue("no WaveHalted", w.haltedRecords().isEmpty());
        } finally {
            w.h.close();
        }
    }
}
