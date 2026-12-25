// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertSame;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import java.lang.reflect.Field;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicInteger;

import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.runtime.streamrecord.StreamRecord;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.junit.After;
import org.junit.Before;
import org.junit.Test;

import com.cms.telemetry.ota.OtaStatusMembership.Members;
import com.cms.telemetry.ota.OtaStatusProcessor.CampaignTableWriter;
import com.cms.telemetry.ota.OtaStatusRecords.StatusEvent;
import com.cms.telemetry.ota.OtaStatusRecords.VinInput;
import com.cms.telemetry.ota.OtaStatusRecords.WaveInput;
import com.meridian.ota.v1.OtaState;
import com.meridian.ota.v1.OtaStatus;

import software.amazon.awssdk.awscore.exception.AwsErrorDetails;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.DynamoDbException;
import software.amazon.awssdk.services.dynamodb.model.ProvisionedThroughputExceededException;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemRequest;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemResponse;

/**
 * Security cycle 1 flink-status W3: car-supplied {@code campaignId}/{@code offerId} are bounded before any state,
 * membership load or table call; a DynamoDB {@code ValidationException} is counted and dropped; retryable errors are
 * retried 3 times, then thrown; logs carry only {@link OtaStatusRecords#redact} of the ids.
 */
public class OtaStatusBoundsTest {

    private static final String CID = "camp-1";
    private static final String VIN = "MRDN0000000000001";
    private static final long T0 = 1_765_000_000_000L;

    private static String repeat(char c, int n) {
        StringBuilder b = new StringBuilder(n);
        for (int i = 0; i < n; i++) {
            b.append(c);
        }
        return b.toString();
    }

    static final class CountingMetrics implements OtaMetrics {
        private static final long serialVersionUID = 1L;
        final Map<String, Integer> counts = new HashMap<>();

        @Override
        public void inc(String name) {
            counts.merge(name, 1, Integer::sum);
        }

        @Override
        public void record(String name, long value) {
        }

        int of(String name) {
            return counts.getOrDefault(name, 0);
        }
    }

    /** Wave 1 of {@link #CID} has {@link #VIN} as its only signed member; counts every load. */
    static final class CountingLoader implements OtaStatusMembership.Loader {
        private static final long serialVersionUID = 1L;
        static final AtomicInteger LOADS = new AtomicInteger();

        @Override
        public Members load(String campaignId, int wave) {
            LOADS.incrementAndGet();
            if (!CID.equals(campaignId) || wave != 1) {
                return Members.NONE;
            }
            return Members.of(List.of(VIN), 1, T0 - 1);
        }
    }

    /** ota-vehicle-status that answers every write with {@code error} (null: success); counts attempts. */
    static final class ScriptedDdb implements DynamoDbClient {
        final List<UpdateItemRequest> attempts = new ArrayList<>();
        RuntimeException error;

        @Override
        public UpdateItemResponse updateItem(UpdateItemRequest r) {
            attempts.add(r);
            if (error != null) {
                throw error;
            }
            return UpdateItemResponse.builder().build();
        }

        @Override
        public software.amazon.awssdk.services.dynamodb.model.GetItemResponse getItem(
                software.amazon.awssdk.services.dynamodb.model.GetItemRequest r) {
            throw error;
        }

        @Override
        public String serviceName() {
            return "dynamodb";
        }

        @Override
        public void close() {
        }
    }

    private static RuntimeException validation() {
        return DynamoDbException.builder().statusCode(400).message("key too large")
                .awsErrorDetails(AwsErrorDetails.builder().errorCode("ValidationException")
                        .errorMessage("One or more parameter values were invalid").build())
                .build();
    }

    private static RuntimeException throttling() {
        return ProvisionedThroughputExceededException.builder().statusCode(400).message("throttled")
                .awsErrorDetails(AwsErrorDetails.builder().errorCode("ProvisionedThroughputExceededException")
                        .errorMessage("throttled").build())
                .build();
    }

    private OtaStatusVinFunction vinFn;
    private KeyedOneInputStreamOperatorTestHarness<String, VinInput, WaveInput> vin;
    private ScriptedDdb table;
    private CountingMetrics metrics;

    private static void setField(Object target, String name, Object value) throws Exception {
        Field f = OtaStatusVinFunction.class.getDeclaredField(name);
        f.setAccessible(true);
        if (value instanceof DynamoDbClient) {
            ((DynamoDbClient) f.get(target)).close();
        }
        f.set(target, value);
    }

    @Before
    public void setUp() throws Exception {
        CountingLoader.LOADS.set(0);
        vinFn = new OtaStatusVinFunction("ota-vehicle-status", "us-west-2", 4, new CountingLoader());
        vin = new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(vinFn),
                new OtaStatusProcessor.VinKey(), Types.STRING);
        vin.open();
        table = new ScriptedDdb();
        metrics = new CountingMetrics();
        setField(vinFn, "ddb", table);
        setField(vinFn, "metrics", metrics);
        vin.setProcessingTime(T0);
    }

    @After
    public void tearDown() throws Exception {
        vin.close();
    }

    private void send(String campaignId, String offerId) throws Exception {
        vin.processElement(new StreamRecord<>(VinInput.status(new StatusEvent(VIN, offerId, campaignId,
                OtaState.OTA_STATE_FAILED, 1, T0, 100, "REASON_CODE_UNSPECIFIED"))));
    }

    private void assertNoTrace() throws Exception {
        assertTrue("no ota-vehicle-status write", table.attempts.isEmpty());
        assertEquals("no membership load", 0, CountingLoader.LOADS.get());
        assertTrue("nothing for the wave stage", vin.extractOutputValues().isEmpty());
        assertNull("no seq state", SavepointScenarios.value(vin, VIN, OtaStatusVinFunction.STAGE));
        assertNull("no offer state", SavepointScenarios.value(vin, VIN, OtaStatusVinFunction.OFFERS));
    }

    private static byte[] status(String campaignId, String offerId) {
        return OtaStatus.newBuilder().setCampaignId(campaignId).setOfferId(offerId).setSeq(1)
                .setState(OtaState.OTA_STATE_FAILED).build().toByteArray();
    }

    private static final byte[] KEY = VIN.getBytes(StandardCharsets.UTF_8);

    @Test
    public void deserializerDropsAnOversizeCampaignIdAndOfferId() {
        CountingMetrics m = new CountingMetrics();
        assertNull(OtaStatusRecords.toStatusEvent(KEY, status(repeat('c', 2000), "offer-1"), m));
        assertNull(OtaStatusRecords.toStatusEvent(KEY, status(repeat('c', 65), "offer-1"), m));
        assertNull(OtaStatusRecords.toStatusEvent(KEY, status(CID, repeat('o', 100)), m));
        assertEquals(3, m.of(OtaMetrics.STATUS_MALFORMED));
        // At the limit both pass.
        StatusEvent ok = OtaStatusRecords.toStatusEvent(KEY, status(repeat('c', 64), repeat('o', 64)), m);
        assertEquals(repeat('c', 64), ok.campaignId);
        assertEquals(3, m.of(OtaMetrics.STATUS_MALFORMED));
    }

    @Test
    public void deserializerDropsANonPrintableCampaignId() {
        CountingMetrics m = new CountingMetrics();
        assertNull(OtaStatusRecords.toStatusEvent(KEY, status("camp\n1", "offer-1"), m));
        assertNull(OtaStatusRecords.toStatusEvent(KEY, status("camp-\u00e9", "offer-1"), m));
        assertEquals(2, m.of(OtaMetrics.STATUS_MALFORMED));
    }

    @Test
    public void oversizeIdsReachingTheVinStageLeaveNoTraceAndDoNotThrow() throws Exception {
        try {
            send(repeat('c', 2000), "offer-1");
            send(CID, repeat('o', 100));
            send("camp\u00071", "offer-1");
        } catch (Exception e) {
            fail("an oversize id must be dropped, not thrown: " + e);
        }
        assertNoTrace();
        assertEquals(3, metrics.of(OtaMetrics.STATUS_MALFORMED));
    }

    @Test
    public void aValidationExceptionIsCountedAndDroppedNotThrown() throws Exception {
        table.error = validation();
        try {
            send(CID, OtaOfferIds.of(CID, 1, VIN));
        } catch (Exception e) {
            fail("a ValidationException must be counted and dropped, not thrown: " + e);
        }
        assertEquals("one attempt: a ValidationException is not retried", 1, table.attempts.size());
        assertEquals(1, metrics.of(OtaStatusRecords.STATUS_WRITE_REJECTED));
        assertTrue("dropped: nothing for the wave stage", vin.extractOutputValues().isEmpty());
        assertNull("dropped: no offer state", SavepointScenarios.value(vin, VIN, OtaStatusVinFunction.OFFERS));
    }

    @Test
    public void throttlingIsRetriedThreeTimesThenThrown() throws Exception {
        RuntimeException err = throttling();
        table.error = err;
        try {
            send(CID, OtaOfferIds.of(CID, 1, VIN));
            fail("throttling after 3 attempts must be thrown (the job replays the status)");
        } catch (Exception e) {
            assertSame(err, rootOf(e, err));
        }
        assertEquals(3, table.attempts.size());
        assertEquals(0, metrics.of(OtaStatusRecords.STATUS_WRITE_REJECTED));
    }

    @Test
    public void throttlingThatClearsIsRetriedAndApplied() throws Exception {
        RuntimeException err = throttling();
        AtomicInteger calls = new AtomicInteger();
        String r = OtaStatusRecords.withRetry(() -> {
            if (calls.incrementAndGet() < 3) {
                throw err;
            }
            return "ok";
        });
        assertEquals("ok", r);
        assertEquals(3, calls.get());
    }

    @Test
    public void campaignTableHaltWriteIsRetriedThenThrown() {
        ScriptedDdb ddb = new ScriptedDdb();
        RuntimeException err = throttling();
        ddb.error = err;
        try {
            new CampaignTableWriter("ota-campaigns").writeHalt(ddb, CID, 1, T0, "FAILURE_RATE");
            fail("throttling after 3 attempts must be thrown");
        } catch (RuntimeException e) {
            assertSame(err, e);
        }
        assertEquals(3, ddb.attempts.size());
    }

    @Test
    public void redactedIdsCarryLengthAndHashPrefixNeverTheId() {
        String id = "camp-secret-\nline";
        String r = OtaStatusRecords.redact(id);
        assertFalse(r, r.contains("camp"));
        assertFalse(r, r.contains("\n"));
        assertTrue(r, r.matches("len=17 sha256=[0-9a-f]{8}"));
        assertEquals(r, OtaStatusRecords.redact(id));
        assertFalse(OtaStatusRecords.redact(repeat('x', 2000)).contains("xx"));
    }

    private static Throwable rootOf(Throwable e, Throwable target) {
        for (Throwable t = e; t != null; t = t.getCause()) {
            if (t == target) {
                return t;
            }
        }
        return e;
    }
}
