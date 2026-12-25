// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import java.lang.reflect.Field;
import java.util.Collections;
import java.util.List;
import java.util.concurrent.atomic.AtomicLong;

import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.api.operators.co.CoBroadcastWithKeyedOperator;
import org.apache.flink.streaming.runtime.streamrecord.StreamRecord;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.apache.flink.streaming.util.KeyedTwoInputStreamOperatorTestHarness;
import org.junit.Test;

import com.cms.telemetry.ota.OtaStatusProcessor.Thresholds;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveStage;
import com.cms.telemetry.ota.OtaStatusRecords.ControlOut;
import com.cms.telemetry.ota.OtaStatusRecords.StatusEvent;
import com.cms.telemetry.ota.OtaStatusRecords.VinInput;
import com.cms.telemetry.ota.OtaStatusRecords.WaveInput;
import com.cms.telemetry.ota.OtaSyncRecords.Control;
import com.meridian.ota.v1.OtaState;

import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemRequest;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemResponse;

/**
 * Group 5 review cycle 1 (stall Warning): downtime of the status app must not look like silence from the cars. Stalls
 * are not counted for {@code stallMs} after the wave operator opens, and a car's state time is its record's Kafka
 * timestamp, not this app's processing time.
 */
public class OtaStatusStallTest {

    private static final String CID = "camp-1";
    private static final String VIN = "MRDN0000000000001";
    private static final long T0 = 1_765_000_000_000L;
    private static final long WINDOW = 3_600_000L;
    private static final long SLIDE = 60_000L;
    private static final long STALL = 30 * 60_000L;

    private static Thresholds thresholds() {
        return new Thresholds(0.2, 0.05, WINDOW, SLIDE, STALL, -1L, 1L, 600_000L);
    }

    private static final class WaveHarness {
        final OtaStatusWaveFunction fn = new OtaStatusWaveFunction("ota-campaigns", "us-west-2", thresholds());
        final KeyedTwoInputStreamOperatorTestHarness<String, WaveInput, Control, ControlOut> h;

        WaveHarness() throws Exception {
            h = new KeyedTwoInputStreamOperatorTestHarness<>(
                    new CoBroadcastWithKeyedOperator<>(fn, Collections.singletonList(OtaStatusWaveFunction.CONTROL)),
                    new OtaStatusProcessor.WaveKey(), null, Types.STRING);
        }

        /** Swaps the function's DynamoDB client (built in open()) for the offline campaign-table fake. */
        FakeCampaignTable fakeDdb(long nowMs) throws Exception {
            FakeCampaignTable fake = new FakeCampaignTable(new AtomicLong(nowMs));
            Field f = OtaStatusWaveFunction.class.getDeclaredField("ddb");
            f.setAccessible(true);
            ((DynamoDbClient) f.get(fn)).close();
            f.set(fn, fake);
            return fake;
        }

        WaveStage stage() throws Exception {
            return SavepointScenarios.value(h, CID + "#1", OtaStatusWaveFunction.STAGE);
        }

        long halts() {
            return h.getOutput().stream().filter(o -> o instanceof StreamRecord).count();
        }
    }

    /** A wave with one admitted car DOWNLOADING since record time T0, snapshotted at processing time T0. */
    private static OperatorSubtaskState checkpointWithADownloadingCar() throws Exception {
        WaveHarness w = new WaveHarness();
        try {
            w.h.open();
            w.h.setProcessingTime(T0);
            w.fakeDdb(T0);
            w.h.processElement1(new StreamRecord<>(new WaveInput(CID, 1, VIN, OtaState.OTA_STATE_DOWNLOADING, T0)));
            return w.h.snapshot(1L, T0);
        } finally {
            w.h.close();
        }
    }

    /** Restores the checkpoint into an operator opened at processing time {@code openedAtMs}. */
    private static WaveHarness restoredAt(OperatorSubtaskState state, long openedAtMs) throws Exception {
        WaveHarness w = new WaveHarness();
        w.h.setup();
        w.h.setProcessingTime(openedAtMs);
        w.h.initializeState(state);
        w.h.open();
        return w;
    }

    // --------------------------------------------------------- (a) restore grace

    @Test
    public void aRestoreAfterDowntimeLongerThanTheStallDoesNotStallOrHaltBeforeTheBacklogIsRead() throws Exception {
        OperatorSubtaskState state = checkpointWithADownloadingCar();
        long restoredAt = T0 + 2 * STALL; // the app was down for twice the stall window
        WaveHarness w = restoredAt(state, restoredAt);
        try {
            FakeCampaignTable ddb = w.fakeDdb(restoredAt);
            // The restored tick and its catch-up chain fire before any backlog record is processed.
            w.h.setProcessingTime(restoredAt + 5 * SLIDE);
            assertTrue("the restored tick ran", w.h.numProcessingTimeTimers() == 1);
            WaveStage s = w.stage();
            assertTrue("no car is stalled during the restore grace", s.stalled.isEmpty());
            assertFalse("no halt during the restore grace", s.isHalted());
            assertEquals("no WaveHalted published", 0, w.halts());
            assertTrue("no halt write attempted", ddb.attempted.isEmpty());
        } finally {
            w.h.close();
        }
    }

    // --------------------------------------------------------- (b) after the grace

    @Test
    public void afterTheGraceACarSilentLongerThanTheStallByRecordTimeIsStalled() throws Exception {
        OperatorSubtaskState state = checkpointWithADownloadingCar();
        long restoredAt = T0 + 2 * STALL;
        WaveHarness w = restoredAt(state, restoredAt);
        try {
            FakeCampaignTable ddb = w.fakeDdb(restoredAt);
            w.h.setProcessingTime(restoredAt + 5 * SLIDE);
            assertTrue(w.stage().stalled.isEmpty());
            // A backlog record read during the grace: the car progressed at record time T0 + STALL, then went silent.
            w.h.processElement1(new StreamRecord<>(
                    new WaveInput(CID, 1, VIN, OtaState.OTA_STATE_STAGING, T0 + STALL)));
            // Past the grace (restoredAt + STALL): silence since T0 + STALL is longer than the stall window.
            w.h.setProcessingTime(restoredAt + STALL + 2 * SLIDE);
            WaveStage s = w.stage();
            assertEquals("the silent car is counted stalled after the grace", List.of(VIN),
                    List.copyOf(s.stalled));
            assertTrue("a stalled car counts as failed and halts the wave", s.isHalted());
            assertFalse("the halt was written", ddb.attempted.isEmpty());
        } finally {
            w.h.close();
        }
    }

    @Test
    public void afterTheGraceACarThatReportedRecentlyByRecordTimeIsNotStalled() throws Exception {
        OperatorSubtaskState state = checkpointWithADownloadingCar();
        long restoredAt = T0 + 2 * STALL;
        WaveHarness w = restoredAt(state, restoredAt);
        try {
            w.fakeDdb(restoredAt);
            w.h.processElement1(new StreamRecord<>(
                    new WaveInput(CID, 1, VIN, OtaState.OTA_STATE_STAGING, restoredAt + STALL)));
            w.h.setProcessingTime(restoredAt + STALL + 2 * SLIDE);
            assertTrue(w.stage().stalled.isEmpty());
            assertFalse(w.stage().isHalted());
        } finally {
            w.h.close();
        }
    }

    // --------------------------------------------------------- (c) state time = Kafka timestamp

    /** Offline ota-vehicle-status: every conditional write succeeds. */
    private static final class AcceptingDdb implements DynamoDbClient {
        @Override
        public UpdateItemResponse updateItem(UpdateItemRequest r) {
            return UpdateItemResponse.builder().build();
        }

        @Override
        public String serviceName() {
            return "dynamodb";
        }

        @Override
        public void close() {
        }
    }

    private static List<WaveInput> vinStageOutput(StreamRecord<VinInput> record, long processingTimeMs)
            throws Exception {
        // 5S T1: VIN is a signed member of the wave (statuses of non-members are dropped).
        OtaStatusVinFunction fn = new OtaStatusVinFunction("ota-vehicle-status", "us-west-2", 8,
                (cid, wave) -> OtaStatusMembership.Members.of(Collections.singletonList(VIN), 1, 1L));
        try (KeyedOneInputStreamOperatorTestHarness<String, VinInput, WaveInput> h =
                new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(fn),
                        new OtaStatusProcessor.VinKey(), Types.STRING)) {
            h.open();
            Field f = OtaStatusVinFunction.class.getDeclaredField("ddb");
            f.setAccessible(true);
            ((DynamoDbClient) f.get(fn)).close();
            f.set(fn, new AcceptingDdb());
            h.setProcessingTime(processingTimeMs);
            h.processElement(record);
            return h.extractOutputValues();
        }
    }

    private static VinInput downloading() {
        return VinInput.status(new StatusEvent(VIN, OtaOfferIds.of(CID, 1, VIN), CID,
                OtaState.OTA_STATE_DOWNLOADING, 1L, 5_000L, 10, "REASON_CODE_UNSPECIFIED"));
    }

    @Test
    public void aRecordOlderThanItsProcessingTimeCarriesItsKafkaTimestamp() throws Exception {
        long kafkaTs = T0;
        List<WaveInput> out = vinStageOutput(new StreamRecord<>(downloading(), kafkaTs), T0 + 2 * STALL);
        assertEquals(1, out.size());
        assertEquals("state time is the record's Kafka timestamp", kafkaTs, out.get(0).atMs);
    }

    @Test
    public void aRecordWithoutATimestampFallsBackToProcessingTime() throws Exception {
        assertEquals(T0, vinStageOutput(new StreamRecord<>(downloading()), T0).get(0).atMs);
        assertEquals("Kafka NO_TIMESTAMP (-1)", T0, vinStageOutput(new StreamRecord<>(downloading(), -1L), T0)
                .get(0).atMs);
    }

    @Test
    public void aRecordTimestampAheadOfProcessingTimeIsCapped() {
        assertEquals(T0, OtaStatusVinFunction.stateTimeOf(T0 + 1_000L, T0));
    }
}
