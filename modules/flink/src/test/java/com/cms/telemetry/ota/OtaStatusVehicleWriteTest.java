// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;

import org.junit.Test;

import com.cms.telemetry.ota.OtaStatusRecords.StatusEvent;
import com.meridian.ota.v1.OtaState;
import com.meridian.ota.v1.OtaStatus;

import software.amazon.awssdk.awscore.exception.AwsServiceException;
import software.amazon.awssdk.core.exception.SdkClientException;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.ConditionalCheckFailedException;
import software.amazon.awssdk.services.dynamodb.model.PutItemRequest;
import software.amazon.awssdk.services.dynamodb.model.PutItemResponse;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemRequest;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemResponse;

/**
 * The status app's {@code ota-vehicle-status} write is an {@code UpdateItem} conditional on {@code seq} ("Flink apps"
 * item 2), and a malformed {@code ota-status} record never escapes the source (D31).
 */
public class OtaStatusVehicleWriteTest {

    private static final String TABLE = "cms-test-storage-ota-vehicle-status";

    /** Records every call; never PutItem. */
    private static final class FakeDdb implements DynamoDbClient {
        final List<UpdateItemRequest> updates = new ArrayList<>();
        final List<PutItemRequest> puts = new ArrayList<>();
        boolean failCondition;

        @Override
        public UpdateItemResponse updateItem(UpdateItemRequest r) {
            updates.add(r);
            if (failCondition) {
                throw ConditionalCheckFailedException.builder().message("stale").build();
            }
            return UpdateItemResponse.builder().build();
        }

        @Override
        public PutItemResponse putItem(PutItemRequest r) throws AwsServiceException, SdkClientException {
            puts.add(r);
            return PutItemResponse.builder().build();
        }

        @Override
        public String serviceName() {
            return "dynamodb";
        }

        @Override
        public void close() {
        }
    }

    private static StatusEvent installed(long seq) {
        return new StatusEvent("VIN-1", OtaOfferIds.of("camp-1", 2, "VIN-1"), "camp-1", OtaState.OTA_STATE_INSTALLED,
                seq, 5_000L, 100, "REASON_CODE_UNSPECIFIED");
    }

    @Test
    public void applyIsAnUpdateItemConditionalOnALowerOrAbsentSeq() {
        FakeDdb ddb = new FakeDdb();
        assertTrue(OtaStatusVinFunction.apply(ddb, TABLE, installed(7), 2, 9_000L));

        assertTrue("PutItem would overwrite a newer seq", ddb.puts.isEmpty());
        assertEquals(1, ddb.updates.size());
        UpdateItemRequest r = ddb.updates.get(0);
        assertEquals(TABLE, r.tableName());
        assertEquals("VIN-1", r.key().get("vin").s());
        assertEquals("camp-1", r.key().get("campaignId").s());
        assertEquals("seq", r.expressionAttributeNames().get("#seq"));
        assertEquals("attribute_not_exists(#seq) OR #seq < :seq", r.conditionExpression());
        assertEquals("7", r.expressionAttributeValues().get(":seq").n());
        assertEquals("INSTALLED", r.expressionAttributeValues().get(":state").s());
        assertEquals("2", r.expressionAttributeValues().get(":wave").n());
    }

    @Test
    public void aStaleSeqIsRefusedByTheConditionWithoutFailingTheJob() {
        FakeDdb ddb = new FakeDdb();
        ddb.failCondition = true;
        assertFalse(OtaStatusVinFunction.apply(ddb, TABLE, installed(3), 2, 9_000L));
    }

    @Test
    public void waveIsResolvedFromTheOfferId() {
        String offer = OtaOfferIds.of("camp-1", 3, "VIN-1");
        assertEquals(3, OtaStatusRecords.resolveWave("camp-1", "VIN-1", offer, 32));
        assertEquals(-1, OtaStatusRecords.resolveWave("camp-1", "VIN-2", offer, 32));
    }

    @Test
    public void malformedStatusIsDroppedAndCountedNeverThrown() {
        int[] malformed = {0};
        OtaMetrics m = new OtaMetrics() {
            private static final long serialVersionUID = 1L;

            @Override
            public void inc(String name) {
                if (OtaMetrics.STATUS_MALFORMED.equals(name)) {
                    malformed[0]++;
                }
            }

            @Override
            public void record(String name, long value) {
            }
        };
        byte[] key = "VIN-1".getBytes(StandardCharsets.UTF_8);
        byte[][] bad = {null, {(byte) 0xff, (byte) 0xff, (byte) 0xff}, {0x0a, 0x7f}};
        for (byte[] value : bad) {
            try {
                assertNull(OtaStatusProcessor.StatusDeserializer.toInput(key, value, m));
            } catch (RuntimeException escaped) {
                fail("decode exception escaped the source: " + escaped);
            }
        }
        assertEquals(bad.length, malformed[0]);

        byte[] good = OtaStatus.newBuilder().setOfferId("o").setCampaignId("camp-1")
                .setState(OtaState.OTA_STATE_DOWNLOADING).setSeq(1).build().toByteArray();
        OtaStatusRecords.VinInput in = OtaStatusProcessor.StatusDeserializer.toInput(key, good, m);
        assertEquals("VIN-1", in.vin);
        assertEquals(OtaState.OTA_STATE_DOWNLOADING, in.status.state);
    }

    // ---------------------------------------------------------------- D-223c: links from Members

    private static final class Counting implements OtaMetrics {
        private static final long serialVersionUID = 1L;
        final List<String> incs = new ArrayList<>();

        @Override
        public void inc(String name) {
            incs.add(name);
        }

        @Override
        public void record(String name, long value) {
        }
    }

    private static OtaStatusMembership.Members links(String sw, String rc) {
        return OtaStatusMembership.Members.of(List.of("VIN-1"), 1, 1L, sw, rc);
    }

    @Test
    public void bothLinksFromMembersAreSetOnTheWrite() {
        FakeDdb ddb = new FakeDdb();
        Counting m = new Counting();
        assertTrue(OtaStatusVinFunction.apply(ddb, TABLE, installed(7), 2, links("sw-bms-4.2.0", "rc-26V-0001"),
                9_000L, m));
        UpdateItemRequest r = ddb.updates.get(0);
        assertEquals("softwareCampaignId", r.expressionAttributeNames().get("#sw"));
        assertEquals("recallCampaignId", r.expressionAttributeNames().get("#rc"));
        assertEquals("sw-bms-4.2.0", r.expressionAttributeValues().get(":sw").s());
        assertEquals("rc-26V-0001", r.expressionAttributeValues().get(":rc").s());
        assertTrue(r.updateExpression().contains(", #sw = :sw"));
        assertTrue(r.updateExpression().contains(", #rc = :rc"));
        assertTrue(m.incs.isEmpty());
    }

    @Test
    public void emptyLinksAreLeftOutOfTheWrite() {
        FakeDdb ddb = new FakeDdb();
        assertTrue(OtaStatusVinFunction.apply(ddb, TABLE, installed(7), 2, links("", null), 9_000L, new Counting()));
        UpdateItemRequest r = ddb.updates.get(0);
        assertFalse(r.expressionAttributeNames().containsKey("#sw"));
        assertFalse(r.expressionAttributeNames().containsKey("#rc"));
        assertFalse(r.updateExpression().contains("#sw"));
        assertFalse(r.updateExpression().contains("#rc"));
        // The old signature (no Members) writes no links either.
        FakeDdb old = new FakeDdb();
        OtaStatusVinFunction.apply(old, TABLE, installed(7), 2, 9_000L);
        assertFalse(old.updates.get(0).expressionAttributeNames().containsValue("recallCampaignId"));
    }

    @Test
    public void anInvalidLinkIsDroppedAndCountedTheStatusStillWritten() {
        String tooLong = "r".repeat(OtaOfferIds.MAX_BYTES + 1);
        for (String bad : new String[] {"rc-\n-1", "rc-\u00e9", tooLong}) {
            FakeDdb ddb = new FakeDdb();
            Counting m = new Counting();
            assertTrue(OtaStatusVinFunction.apply(ddb, TABLE, installed(7), 2, links("sw-1", bad), 9_000L, m));
            UpdateItemRequest r = ddb.updates.get(0);
            assertFalse("invalid recall link written", r.expressionAttributeNames().containsKey("#rc"));
            assertFalse(r.expressionAttributeValues().containsKey(":rc"));
            assertEquals("sw-1", r.expressionAttributeValues().get(":sw").s());
            assertEquals(List.of(OtaStatusRecords.STATUS_LINK_INVALID), m.incs);
        }
        // At the bound it is written.
        FakeDdb ddb = new FakeDdb();
        String atBound = "r".repeat(OtaOfferIds.MAX_BYTES);
        OtaStatusVinFunction.apply(ddb, TABLE, installed(7), 2, links(atBound, ""), 9_000L, new Counting());
        assertEquals(atBound, ddb.updates.get(0).expressionAttributeValues().get(":sw").s());
    }
}
