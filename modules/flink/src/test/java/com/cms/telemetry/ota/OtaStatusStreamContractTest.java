// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertTrue;

import java.io.InputStream;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.Iterator;
import java.util.List;
import java.util.Set;
import java.util.TreeSet;

import org.junit.Test;

import com.cms.telemetry.ota.OtaStatusRecords.StatusEvent;
import com.cms.telemetry.ota.OtaStatusRecords.TargetResult;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.meridian.ota.v1.OtaState;

import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemRequest;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemResponse;

/**
 * D-223e: the ADP stream transformer's fixture of {@code ota-vehicle-status} stream records, copied byte-for-byte from
 * ADP ({@code platform-foundation/source/optional/cms_ingest/stream_transformer/tests/fixtures/
 * ota_vehicle_status_stream.json}) and pinned by SHA-256. The attribute names of a full write (wave, perTarget, both
 * links) equal record {@code ota-b}'s {@code NewImage} names minus the {@code <STATE>AtMs} names, and every
 * {@code <STATE>AtMs} in the fixture names a real state. A change on either side fails here; update the copy and the
 * digest only together with ADP.
 */
public class OtaStatusStreamContractTest {

    static final String FIXTURE = "/ota/adp/ota_vehicle_status_stream.json";
    static final String SHA256 = "1c008e6a1161da4123aeb47afd0a58402da10aa631753b972560d26e4aff819c";
    private static final String AT_MS = "AtMs";

    private static byte[] fixtureBytes() throws Exception {
        try (InputStream is = OtaStatusStreamContractTest.class.getResourceAsStream(FIXTURE)) {
            assertNotNull("missing " + FIXTURE, is);
            return is.readAllBytes();
        }
    }

    private static JsonNode record(JsonNode root, String eventId) {
        for (JsonNode r : root.path("records")) {
            if (eventId.equals(r.path("eventID").asText())) {
                return r;
            }
        }
        throw new AssertionError("no record " + eventId);
    }

    private static final class Capture implements DynamoDbClient {
        final List<UpdateItemRequest> updates = new ArrayList<>();

        @Override
        public UpdateItemResponse updateItem(UpdateItemRequest r) {
            updates.add(r);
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

    @Test
    public void fixtureIsAdpsByteForByte() throws Exception {
        byte[] d = MessageDigest.getInstance("SHA-256").digest(fixtureBytes());
        StringBuilder hex = new StringBuilder();
        for (byte b : d) {
            hex.append(String.format("%02x", b & 0xff));
        }
        assertEquals("fixture differs from ADP's pinned copy", SHA256, hex.toString());
    }

    @Test
    public void aFullWritesAttributeNamesAreRecordBsNamesMinusStateTimes() throws Exception {
        JsonNode b = record(new ObjectMapper().readTree(fixtureBytes()), "ota-b");
        JsonNode image = b.path("dynamodb").path("NewImage");
        Set<String> expected = new TreeSet<>();
        for (Iterator<String> it = image.fieldNames(); it.hasNext();) {
            String n = it.next();
            if (!n.endsWith(AT_MS) || "carTimeMs".equals(n) || "updatedAtMs".equals(n)) {
                expected.add(n);
            }
        }

        OtaState state = OtaState.valueOf("OTA_STATE_" + image.path("state").path("S").asText());
        List<TargetResult> perTarget = List.of(new TargetResult("BMS", "INSTALLED", "4.1.3", "4.2.0", null));
        StatusEvent ev = new StatusEvent(image.path("vin").path("S").asText(), "offer-0001",
                image.path("campaignId").path("S").asText(), state, 9L, 1L, 100, "REASON_CODE_UNSPECIFIED", perTarget);
        OtaStatusMembership.Members members = OtaStatusMembership.Members.of(List.of(ev.vin), 1, 1L,
                image.path("softwareCampaignId").path("S").asText(), image.path("recallCampaignId").path("S").asText());
        Capture ddb = new Capture();
        assertTrue(OtaStatusVinFunction.apply(ddb, "t", ev, image.path("wave").path("N").asInt(), members, 2L,
                new OtaMetrics() {
                    private static final long serialVersionUID = 1L;

                    @Override
                    public void inc(String name) {
                        throw new AssertionError("unexpected metric " + name);
                    }

                    @Override
                    public void record(String name, long value) {
                    }
                }));
        UpdateItemRequest r = ddb.updates.get(0);
        String stateAt = OtaStatusRecords.stateName(state) + AT_MS;
        assertEquals("the write's state time is the fixture's", stateAt, r.expressionAttributeNames().get("#stateAt"));
        assertTrue(image.has(stateAt));
        Set<String> written = new TreeSet<>(r.key().keySet());
        for (String n : r.expressionAttributeNames().values()) {
            if (!n.equals(stateAt)) {
                written.add(n);
            }
        }
        assertEquals(expected, written);
    }

    @Test
    public void everyStateTimeInTheFixtureNamesARealState() throws Exception {
        Set<String> states = new HashSet<>();
        for (OtaState s : OtaState.values()) {
            if (s != OtaState.UNRECOGNIZED && s != OtaState.OTA_STATE_UNSPECIFIED) {
                states.add(OtaStatusRecords.stateName(s));
            }
        }
        int seen = 0;
        for (JsonNode rec : new ObjectMapper().readTree(fixtureBytes()).path("records")) {
            for (Iterator<String> it = rec.path("dynamodb").path("NewImage").fieldNames(); it.hasNext();) {
                String n = it.next();
                if (n.endsWith(AT_MS) && !"carTimeMs".equals(n) && !"updatedAtMs".equals(n)) {
                    String st = n.substring(0, n.length() - AT_MS.length());
                    assertTrue(rec.path("eventID").asText() + ": " + n + " names no state", states.contains(st));
                    seen++;
                }
            }
        }
        assertTrue("fixture carries state times", seen > 0);
    }
}
