// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.lang.reflect.Field;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;

import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.api.operators.co.CoBroadcastWithKeyedOperator;
import org.apache.flink.streaming.runtime.streamrecord.StreamRecord;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.apache.flink.streaming.util.KeyedTwoInputStreamOperatorTestHarness;
import org.junit.After;
import org.junit.Before;
import org.junit.Test;

import com.cms.telemetry.ota.OtaStatusMembership.Members;
import com.cms.telemetry.ota.OtaStatusProcessor.Thresholds;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveStage;
import com.cms.telemetry.ota.OtaStatusRecords.ControlOut;
import com.cms.telemetry.ota.OtaStatusRecords.StatusEvent;
import com.cms.telemetry.ota.OtaStatusRecords.VinInput;
import com.cms.telemetry.ota.OtaStatusRecords.WaveInput;
import com.cms.telemetry.ota.OtaSyncRecords.Control;
import com.meridian.ota.v1.OtaState;

import software.amazon.awssdk.core.ResponseBytes;
import software.amazon.awssdk.core.SdkBytes;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.GetItemRequest;
import software.amazon.awssdk.services.dynamodb.model.GetItemResponse;
import software.amazon.awssdk.services.s3.S3Client;
import software.amazon.awssdk.services.s3.model.GetObjectRequest;
import software.amazon.awssdk.services.s3.model.GetObjectResponse;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemRequest;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemResponse;

/**
 * Security cycle 1, Group 5S T1: wave membership is the wave's signed assignment (the first {@code signedVinCount}
 * VINs of {@code ota/assignments/<cid>/wave-<n>.json}), never the status. Driven through {@link OtaStatusVinFunction}
 * and {@link OtaStatusWaveFunction} harnesses: a non-member's status changes neither the halt decision, nor
 * {@code WAVE_READY}, nor {@code ota-vehicle-status}; {@code WAVE_READY} needs every signed car terminal; made-up
 * campaign ids cost one membership load each per minute and create no state.
 */
public class OtaStatusMembershipTest {

    private static final String CID = "camp-1";
    private static final long T0 = 1_765_000_000_000L;
    private static final long WINDOW = 15 * 60_000L;
    private static final long SLIDE = 60_000L;
    private static final long STALL = 30 * 60_000L;
    private static final long WATCH = 120_000L;
    private static final int SIGNED = 10;
    /** The assignment file holds 12 VINs; only the first {@link #SIGNED} were signed. */
    private static final int FILE = 12;

    /** The campaign row's links (D-223c), served by the loader with the membership. */
    static final String SW = "sw-bms-4.2.0";
    static final String RC = "rc-26V-0001";

    private static String member(int i) {
        return String.format("MRDN%013d", i);
    }

    private static String stranger(int i) {
        return String.format("MOUT%013d", i);
    }

    /** Wave 1 of {@link #CID}: the 12-VIN file signed over its first 10. Anything else: no authorization. */
    static final class FakeLoader implements OtaStatusMembership.Loader {
        private static final long serialVersionUID = 1L;
        final AtomicInteger loads = new AtomicInteger();

        @Override
        public Members load(String campaignId, int wave) {
            loads.incrementAndGet();
            if (!CID.equals(campaignId) || wave != 1) {
                return Members.NONE;
            }
            List<String> file = new ArrayList<>();
            for (int i = 0; i < FILE; i++) {
                file.add(member(i));
            }
            return Members.of(file, SIGNED, T0 - 1, SW, RC);
        }
    }

    /** Offline ota-vehicle-status: counts every conditional write. */
    static final class CountingDdb implements DynamoDbClient {
        final List<UpdateItemRequest> writes = new ArrayList<>();

        @Override
        public UpdateItemResponse updateItem(UpdateItemRequest r) {
            writes.add(r);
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

    private FakeLoader loader;
    private OtaStatusVinFunction vinFn;
    private OtaStatusWaveFunction waveFn;
    private KeyedOneInputStreamOperatorTestHarness<String, VinInput, WaveInput> vin;
    private KeyedTwoInputStreamOperatorTestHarness<String, WaveInput, Control, ControlOut> wave;
    private CountingDdb vehicleStatus;
    private FakeCampaignTable campaigns;

    private static void swapDdb(Class<?> c, Object fn, DynamoDbClient fake) throws Exception {
        Field f = c.getDeclaredField("ddb");
        f.setAccessible(true);
        ((DynamoDbClient) f.get(fn)).close();
        f.set(fn, fake);
    }

    private static AttributeValue num(String v) {
        return AttributeValue.builder().n(v).build();
    }

    @Before
    public void setUp() throws Exception {
        loader = new FakeLoader();
        vinFn = new OtaStatusVinFunction("ota-vehicle-status", "us-west-2", 4, loader);
        vin = new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(vinFn),
                new OtaStatusProcessor.VinKey(), Types.STRING);
        vin.open();
        vehicleStatus = new CountingDdb();
        swapDdb(OtaStatusVinFunction.class, vinFn, vehicleStatus);

        waveFn = new OtaStatusWaveFunction("ota-campaigns", "us-west-2",
                new Thresholds(0.2, 0.05, WINDOW, SLIDE, STALL, -1L, 1L, WATCH), loader);
        wave = new KeyedTwoInputStreamOperatorTestHarness<>(
                new CoBroadcastWithKeyedOperator<>(waveFn, Collections.singletonList(OtaStatusWaveFunction.CONTROL)),
                new OtaStatusProcessor.WaveKey(), null, Types.STRING);
        wave.open();
        campaigns = new FakeCampaignTable(new AtomicLong(T0));
        campaigns.row.put("status", AttributeValue.builder().s("RUNNING").build());
        campaigns.row.put("thresholds", AttributeValue.builder().m(Map.of("maxFailureRate", num("0.2"),
                "maxCriticalEvents", num("0"), "minTerminal", num("1"))).build());
        campaigns.row.put("watchWindowMs", num(Long.toString(WATCH)));
        List<AttributeValue> waves = new ArrayList<>();
        for (int n = 1; n <= 3; n++) {
            waves.add(AttributeValue.builder().m(Map.of("wave", num(Integer.toString(n)))).build());
        }
        campaigns.row.put("waves", AttributeValue.builder().l(waves).build());
        swapDdb(OtaStatusWaveFunction.class, waveFn, campaigns);
        vin.setProcessingTime(T0);
        wave.setProcessingTime(T0);
    }

    @After
    public void tearDown() throws Exception {
        vin.close();
        wave.close();
    }

    /** One status through the VIN stage at processing time {@code nowMs}; what it forwards goes to the wave stage. */
    private void report(String car, String campaignId, OtaState st, long seq, long nowMs) throws Exception {
        vin.setProcessingTime(nowMs);
        vin.processElement(new StreamRecord<>(VinInput.status(new StatusEvent(car, OtaOfferIds.of(campaignId, 1, car),
                campaignId, st, seq, nowMs, 100, "REASON_CODE_UNSPECIFIED"))));
        List<WaveInput> out = vin.extractOutputValues();
        vin.getOutput().clear();
        for (WaveInput w : out) {
            wave.processElement1(new StreamRecord<>(w));
        }
    }

    private void tickTo(long nowMs) throws Exception {
        for (long t = T0 + SLIDE; t <= nowMs; t += SLIDE) {
            campaigns.clock.set(t);
            wave.setProcessingTime(t);
        }
    }

    private int attempts(String attribute) {
        int n = 0;
        for (UpdateItemRequest r : campaigns.attempted) {
            if (r.expressionAttributeNames().containsValue(attribute)) {
                n++;
            }
        }
        return n;
    }

    private WaveStage stage() throws Exception {
        return SavepointScenarios.value(wave, CID + "#1", OtaStatusWaveFunction.STAGE);
    }

    @Test
    public void nonMemberFailuresNeitherHaltTheWaveNorReachTheTable() throws Exception {
        // Members: 1 FAILED of 10 (below 0.2).
        for (int i = 0; i < SIGNED; i++) {
            report(member(i), CID, i == 0 ? OtaState.OTA_STATE_FAILED : OtaState.OTA_STATE_INSTALLED, 1, T0);
        }
        // Non-members: the two unsigned VINs at the file's end and four cars from nowhere. Counted, 7/16 would halt;
        // the file's tail alone would make 3/12.
        for (int i = SIGNED; i < FILE; i++) {
            report(member(i), CID, OtaState.OTA_STATE_FAILED, 1, T0);
        }
        for (int i = 0; i < 4; i++) {
            report(stranger(i), CID, OtaState.OTA_STATE_FAILED, 1, T0);
        }
        assertEquals("only members are written to ota-vehicle-status", SIGNED, vehicleStatus.writes.size());
        tickTo(T0 + 2 * SLIDE);
        assertEquals("no halt", 0, attempts("haltHistory"));
        assertEquals("only members are admitted", SIGNED, stage().admitted.size());
        assertTrue(stage().admitted.containsAll(List.of(member(0), member(SIGNED - 1))));
    }

    @Test
    public void nonMemberInstallsDoNotCompleteAWaveWithASilentCar() throws Exception {
        // Nine members INSTALLED, member 9 silent; an unsigned file VIN and a stranger report INSTALLED.
        for (int i = 0; i < SIGNED - 1; i++) {
            report(member(i), CID, OtaState.OTA_STATE_INSTALLED, 1, T0);
        }
        report(member(SIGNED), CID, OtaState.OTA_STATE_INSTALLED, 1, T0);
        report(stranger(0), CID, OtaState.OTA_STATE_INSTALLED, 1, T0);
        assertEquals(SIGNED - 1, vehicleStatus.writes.size());
        tickTo(T0 + WATCH + 3 * SLIDE);
        assertEquals("9 of 10 terminal: no WAVE_READY#2", 0, attempts("WAVE_READY#2"));
        assertEquals(0, attempts("haltHistory"));
    }

    @Test
    public void tenOfTenTerminalWritesWaveReady() throws Exception {
        for (int i = 0; i < SIGNED; i++) {
            report(member(i), CID, i == 0 ? OtaState.OTA_STATE_FAILED : OtaState.OTA_STATE_INSTALLED, 1, T0);
        }
        tickTo(T0 + WATCH + 3 * SLIDE);
        assertEquals("every signed car terminal: WAVE_READY#2 written once", 1, attempts("WAVE_READY#2"));
        assertEquals(1, campaigns.writes.size());
    }

    @Test
    public void aThousandFakeCampaignIdsLoadOncePerMinuteAndCreateNoState() throws Exception {
        String car = member(0);
        for (int round = 0; round < 3; round++) {
            for (int i = 0; i < 1_000; i++) {
                report(car, String.format("fake-%04d", i), OtaState.OTA_STATE_INSTALLED, round + 1L,
                        T0 + round * 20_000L);
            }
        }
        assertEquals("one load per fake key inside a minute", 1_000, loader.loads.get());
        assertEquals("nothing written", 0, vehicleStatus.writes.size());
        assertNull("no offer state", SavepointScenarios.value(vin, car, OtaStatusVinFunction.OFFERS));
        assertTrue("no seq recorded", SavepointScenarios.value(vin, car, OtaStatusVinFunction.STAGE) == null
                || SavepointScenarios.value(vin, car, OtaStatusVinFunction.STAGE).lastSeqByOffer.isEmpty());
        assertEquals("no wave timers", 0, wave.numProcessingTimeTimers());

        report(car, "fake-0000", OtaState.OTA_STATE_INSTALLED, 9L, T0 + OtaStatusMembership.RELOAD_MS);
        assertEquals("reloaded once after a minute", 1_001, loader.loads.get());
    }

    // ---------------------------------------------------------------- D-223c: links from the campaign row

    @Test
    public void aMembersWriteCarriesTheCampaignRowsLinksNotTheStatus() throws Exception {
        report(member(0), CID, OtaState.OTA_STATE_INSTALLED, 1, T0);
        assertEquals(1, vehicleStatus.writes.size());
        UpdateItemRequest w = vehicleStatus.writes.get(0);
        assertEquals("softwareCampaignId", w.expressionAttributeNames().get("#sw"));
        assertEquals("recallCampaignId", w.expressionAttributeNames().get("#rc"));
        assertEquals(SW, w.expressionAttributeValues().get(":sw").s());
        assertEquals(RC, w.expressionAttributeValues().get(":rc").s());
        assertTrue(w.updateExpression().contains("#sw = :sw"));
        assertTrue(w.updateExpression().contains("#rc = :rc"));
    }

    @Test
    public void cacheExposesTheMembersOnlyForAMemberVin() throws Exception {
        OtaStatusMembership.Cache c = new OtaStatusMembership.Cache(new FakeLoader());
        Members m = c.membersFor(CID, 1, member(0), T0);
        assertEquals(RC, m.recallCampaignId);
        assertEquals(SW, m.softwareCampaignId);
        assertNull("unsigned file tail", c.membersFor(CID, 1, member(SIGNED), T0));
        assertNull("stranger", c.membersFor(CID, 1, stranger(0), T0));
        assertNull("wave < 0", c.membersFor(CID, -1, member(0), T0));
        assertNull("no authorization", c.membersFor("other", 1, member(0), T0));
    }

    /** Campaign table that applies the GetItem projection's top-level names (what DynamoDB returns). */
    static final class ProjectingCampaigns implements DynamoDbClient {
        final Map<String, AttributeValue> row = new java.util.HashMap<>();
        final List<GetItemRequest> gets = new ArrayList<>();

        @Override
        public GetItemResponse getItem(GetItemRequest r) {
            gets.add(r);
            Map<String, AttributeValue> out = new java.util.HashMap<>();
            for (String path : r.projectionExpression().split(",")) {
                String top = path.trim().split("\\.")[0];
                String name = r.expressionAttributeNames().getOrDefault(top, top);
                AttributeValue v = row.get(name);
                if (v != null) {
                    out.put(name, v);
                }
            }
            return GetItemResponse.builder().item(out).build();
        }

        @Override
        public String serviceName() {
            return "dynamodb";
        }

        @Override
        public void close() {
        }
    }

    static final class FakeS3 implements S3Client {
        final byte[] body;

        FakeS3(byte[] body) {
            this.body = body;
        }

        @Override
        public ResponseBytes<GetObjectResponse> getObjectAsBytes(GetObjectRequest r) {
            return ResponseBytes.fromByteArray(GetObjectResponse.builder().build(), body);
        }

        @Override
        public String serviceName() {
            return "s3";
        }

        @Override
        public void close() {
        }
    }

    private static ProjectingCampaigns campaignRow(boolean withLinks) {
        ProjectingCampaigns t = new ProjectingCampaigns();
        byte[] auth = com.meridian.ota.v1.WaveAuthorization.newBuilder().setIssuedAtMs(T0 - 5).build().toByteArray();
        t.row.put("authorizations", AttributeValue.builder().m(Map.of("1", AttributeValue.builder().m(Map.of(
                "signedVinCount", num("2"),
                "authorizationBytes", AttributeValue.builder().b(SdkBytes.fromByteArray(auth)).build())).build()))
                .build());
        t.row.put("status", AttributeValue.builder().s("RUNNING").build());
        if (withLinks) {
            t.row.put("softwareCampaignId", AttributeValue.builder().s(SW).build());
            t.row.put("recallCampaignId", AttributeValue.builder().s(RC).build());
        }
        return t;
    }

    private static final byte[] ASSIGNMENT = ("[\"" + member(0) + "\",\"" + member(1) + "\",\"" + member(2) + "\"]")
            .getBytes(java.nio.charset.StandardCharsets.UTF_8);

    @Test
    public void awsLoaderReadsBothLinksFromTheCampaignRowInOneConsistentRead() throws Exception {
        ProjectingCampaigns t = campaignRow(true);
        OtaStatusMembership.Aws aws = OtaStatusMembership.Aws.withClients("ota-campaigns", "bucket", t,
                new FakeS3(ASSIGNMENT));
        aws.open();
        Members m = aws.load(CID, 1);
        assertEquals(1, t.gets.size());
        assertTrue(t.gets.get(0).consistentRead());
        assertEquals(2, m.signedVinCount);
        assertTrue(m.contains(member(1)));
        assertEquals(SW, m.softwareCampaignId);
        assertEquals(RC, m.recallCampaignId);
        assertNull("only the wave's authorization, links and nothing else are projected",
                t.gets.get(0).expressionAttributeNames().get("#status"));
    }

    @Test
    public void awsLoaderWithoutLinksGivesEmptyLinks() throws Exception {
        OtaStatusMembership.Aws aws = OtaStatusMembership.Aws.withClients("ota-campaigns", "bucket", campaignRow(false),
                new FakeS3(ASSIGNMENT));
        aws.open();
        Members m = aws.load(CID, 1);
        assertTrue(m.known());
        assertEquals("", m.softwareCampaignId);
        assertEquals("", m.recallCampaignId);
    }
}
