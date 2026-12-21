// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import org.junit.Test;

import com.cms.telemetry.ota.OtaStatusRecords.StatusEvent;
import com.meridian.ota.v1.OtaState;
import com.meridian.ota.v1.OtaStatus;
import com.meridian.ota.v1.ReasonCode;
import com.meridian.ota.v1.TargetStatus;

import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.ConditionalCheckFailedException;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemRequest;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemResponse;

/**
 * {@code ota-vehicle-status} holds per-target results (spec "Data", vehicle-status): the write sets {@code perTarget}
 * from {@code OtaStatus.per_target} in car order, never erases it with a status that has none, caps it at 64, and the
 * seq condition still guards it against an older replay.
 */
public class OtaStatusPerTargetTest {

    private static final String TABLE = "cms-test-storage-ota-vehicle-status";
    private static final byte[] KEY = "VIN-1".getBytes(StandardCharsets.UTF_8);

    /** A one-item table that applies SET {@code #perTarget} and {@code #seq} under the seq condition. */
    private static final class FakeDdb implements DynamoDbClient {
        final List<UpdateItemRequest> updates = new ArrayList<>();
        final Map<String, AttributeValue> item = new HashMap<>();

        @Override
        public UpdateItemResponse updateItem(UpdateItemRequest r) {
            updates.add(r);
            Map<String, AttributeValue> v = r.expressionAttributeValues();
            AttributeValue stored = item.get("seq");
            if (stored != null && Long.parseLong(stored.n()) >= Long.parseLong(v.get(":seq").n())) {
                throw ConditionalCheckFailedException.builder().message("stale").build();
            }
            item.put("seq", v.get(":seq"));
            if (r.updateExpression().contains("#perTarget = :perTarget")) {
                item.put(r.expressionAttributeNames().get("#perTarget"), v.get(":perTarget"));
            }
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

    private static final class CountingMetrics implements OtaMetrics {
        private static final long serialVersionUID = 1L;
        final Map<String, Integer> counts = new HashMap<>();

        @Override
        public void inc(String name) {
            counts.merge(name, 1, Integer::sum);
        }

        @Override
        public void record(String name, long value) {
        }

        int get(String name) {
            return counts.getOrDefault(name, 0);
        }
    }

    private static OtaStatus.Builder status(OtaState state, long seq) {
        return OtaStatus.newBuilder().setOfferId(OtaOfferIds.of("camp-1", 2, "VIN-1")).setCampaignId("camp-1")
                .setState(state).setSeq(seq).setCarTimeMs(5_000L);
    }

    private static TargetStatus target(String id, OtaState state, String from, String to, ReasonCode reason) {
        return TargetStatus.newBuilder().setTargetId(id).setState(state).setFromVersion(from).setToVersion(to)
                .setReason(reason).build();
    }

    private static StatusEvent event(OtaStatus s, OtaMetrics m) {
        StatusEvent ev = OtaStatusRecords.toStatusEvent(KEY, s.toByteArray(), m);
        assertTrue("status must decode", ev != null);
        return ev;
    }

    private static List<AttributeValue> perTarget(UpdateItemRequest r) {
        assertEquals("perTarget", r.expressionAttributeNames().get("#perTarget"));
        assertTrue(r.updateExpression().contains("#perTarget = :perTarget"));
        return r.expressionAttributeValues().get(":perTarget").l();
    }

    @Test
    public void perTargetIsAListOfMapsInCarOrderWithReasonOnlyWhenSet() {
        OtaStatus s = status(OtaState.OTA_STATE_FAILED, 7)
                .addPerTarget(target("ZCU_FRONT", OtaState.OTA_STATE_INSTALLED, "1.0.0", "1.1.0",
                        ReasonCode.REASON_CODE_UNSPECIFIED))
                .addPerTarget(target("BMS", OtaState.OTA_STATE_FAILED, "2.0.0", "2.1.0",
                        ReasonCode.REASON_CODE_NOT_APPLICABLE))
                .build();
        FakeDdb ddb = new FakeDdb();
        CountingMetrics m = new CountingMetrics();
        assertTrue(OtaStatusRecords.writeVehicleStatus(ddb, TABLE, event(s, m), 2, 9_000L));

        List<AttributeValue> list = perTarget(ddb.updates.get(0));
        assertEquals(2, list.size());
        Map<String, AttributeValue> first = list.get(0).m();
        assertEquals("ZCU_FRONT", first.get("targetId").s());
        assertEquals("INSTALLED", first.get("state").s());
        assertEquals("1.0.0", first.get("fromVersion").s());
        assertEquals("1.1.0", first.get("toVersion").s());
        assertFalse("reason omitted when unset", first.containsKey("reason"));
        assertEquals(4, first.size());
        Map<String, AttributeValue> second = list.get(1).m();
        assertEquals("BMS", second.get("targetId").s());
        assertEquals("FAILED", second.get("state").s());
        assertEquals("REASON_CODE_NOT_APPLICABLE", second.get("reason").s());
        assertEquals(0, m.get(OtaStatusRecords.PER_TARGET_MALFORMED));
        assertEquals(0, m.get(OtaStatusRecords.PER_TARGET_TRUNCATED));
    }

    @Test
    public void emptyStringsAreOmittedAndATargetWithoutIdIsDroppedAndCountedOnce() {
        OtaStatus s = status(OtaState.OTA_STATE_INSTALLED, 7)
                .addPerTarget(target("", OtaState.OTA_STATE_INSTALLED, "1", "2", ReasonCode.REASON_CODE_UNSPECIFIED))
                .addPerTarget(target("AGENT", OtaState.OTA_STATE_INSTALLED, "", "3.0.0",
                        ReasonCode.REASON_CODE_UNSPECIFIED))
                .addPerTarget(target("", OtaState.OTA_STATE_FAILED, "1", "2", ReasonCode.REASON_CODE_AUTH_REFUSED))
                .build();
        FakeDdb ddb = new FakeDdb();
        CountingMetrics m = new CountingMetrics();
        OtaStatusRecords.writeVehicleStatus(ddb, TABLE, event(s, m), 2, 9_000L);

        List<AttributeValue> list = perTarget(ddb.updates.get(0));
        assertEquals(1, list.size());
        Map<String, AttributeValue> only = list.get(0).m();
        assertEquals("AGENT", only.get("targetId").s());
        assertFalse("empty fromVersion omitted", only.containsKey("fromVersion"));
        assertEquals("3.0.0", only.get("toVersion").s());
        assertEquals("once per status, not per entry", 1, m.get(OtaStatusRecords.PER_TARGET_MALFORMED));
    }

    @Test
    public void aStatusWithoutPerTargetDoesNotEraseEarlierResults() {
        FakeDdb ddb = new FakeDdb();
        CountingMetrics m = new CountingMetrics();
        OtaStatus withResults = status(OtaState.OTA_STATE_INSTALLED, 7)
                .addPerTarget(target("BMS", OtaState.OTA_STATE_INSTALLED, "2.0.0", "2.1.0",
                        ReasonCode.REASON_CODE_UNSPECIFIED))
                .build();
        assertTrue(OtaStatusRecords.writeVehicleStatus(ddb, TABLE, event(withResults, m), 2, 9_000L));
        AttributeValue before = ddb.item.get("perTarget");

        OtaStatus none = status(OtaState.OTA_STATE_DOWNLOADING, 8).build();
        assertTrue(OtaStatusRecords.writeVehicleStatus(ddb, TABLE, event(none, m), 2, 9_500L));

        UpdateItemRequest r = ddb.updates.get(1);
        assertFalse("perTarget must not be in the SET", r.updateExpression().contains("perTarget"));
        assertNull(r.expressionAttributeNames().get("#perTarget"));
        assertNull(r.expressionAttributeValues().get(":perTarget"));
        assertEquals(before, ddb.item.get("perTarget"));
    }

    @Test
    public void perTargetIsCappedAt64AndTruncationIsCounted() {
        OtaStatus.Builder b = status(OtaState.OTA_STATE_INSTALLED, 7);
        for (int i = 0; i < 70; i++) {
            b.addPerTarget(target("T" + i, OtaState.OTA_STATE_INSTALLED, "1", "2", ReasonCode.REASON_CODE_UNSPECIFIED));
        }
        FakeDdb ddb = new FakeDdb();
        CountingMetrics m = new CountingMetrics();
        OtaStatusRecords.writeVehicleStatus(ddb, TABLE, event(b.build(), m), 2, 9_000L);

        List<AttributeValue> list = perTarget(ddb.updates.get(0));
        assertEquals(64, list.size());
        assertEquals("T0", list.get(0).m().get("targetId").s());
        assertEquals("T63", list.get(63).m().get("targetId").s());
        assertEquals(1, m.get(OtaStatusRecords.PER_TARGET_TRUNCATED));
    }

    @Test
    public void anOlderOrDuplicateSeqLeavesPerTargetAsItWas() {
        FakeDdb ddb = new FakeDdb();
        CountingMetrics m = new CountingMetrics();
        OtaStatus newer = status(OtaState.OTA_STATE_INSTALLED, 9)
                .addPerTarget(target("BMS", OtaState.OTA_STATE_INSTALLED, "2.0.0", "2.1.0",
                        ReasonCode.REASON_CODE_UNSPECIFIED))
                .build();
        assertTrue(OtaStatusRecords.writeVehicleStatus(ddb, TABLE, event(newer, m), 2, 9_000L));
        AttributeValue before = ddb.item.get("perTarget");

        for (long seq : new long[] {9, 4}) {
            OtaStatus older = status(OtaState.OTA_STATE_FAILED, seq)
                    .addPerTarget(target("BMS", OtaState.OTA_STATE_FAILED, "2.0.0", "2.1.0",
                            ReasonCode.REASON_CODE_NOT_APPLICABLE))
                    .build();
            assertFalse(OtaStatusRecords.writeVehicleStatus(ddb, TABLE, event(older, m), 2, 9_500L));
        }
        UpdateItemRequest r = ddb.updates.get(2);
        assertEquals("attribute_not_exists(#seq) OR #seq < :seq", r.conditionExpression());
        assertEquals(before, ddb.item.get("perTarget"));
    }
}
