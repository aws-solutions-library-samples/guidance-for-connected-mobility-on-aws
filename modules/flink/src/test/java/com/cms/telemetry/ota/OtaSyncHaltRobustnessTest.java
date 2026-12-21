// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static com.cms.telemetry.ota.SavepointScenarios.CID;
import static com.cms.telemetry.ota.SavepointScenarios.NOW;
import static com.cms.telemetry.ota.SavepointScenarios.V1;
import static com.cms.telemetry.ota.SavepointScenarios.V2;
import static com.cms.telemetry.ota.SavepointScenarios.V4;
import static com.cms.telemetry.ota.SavepointScenarios.V5;
import static com.cms.telemetry.ota.SavepointScenarios.WAVE1;
import static com.cms.telemetry.ota.SavepointScenarios.WAVE2;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.streaming.api.operators.co.CoBroadcastWithKeyedOperator;
import org.apache.flink.streaming.runtime.streamrecord.StreamRecord;
import org.apache.flink.streaming.util.KeyedTwoInputStreamOperatorTestHarness;
import org.junit.Test;

import com.cms.telemetry.ota.OtaSyncProcessor.Signal;
import com.cms.telemetry.ota.OtaSyncRecords.Broadcast;
import com.cms.telemetry.ota.OtaSyncRecords.CampaignRow;
import com.cms.telemetry.ota.OtaSyncRecords.Candidate;
import com.cms.telemetry.ota.OtaSyncRecords.CarEvent;
import com.cms.telemetry.ota.OtaSyncRecords.Control;
import com.cms.telemetry.ota.OtaWaveAdmissionTest.CountingMetrics;
import com.meridian.ota.v1.OfferAction;
import com.meridian.ota.v1.OtaOffer;

import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.ScanRequest;

/**
 * Group 5 review cycle 1 (flink-sync slice): a halted campaign stays visible to checkin HOLDs after the refresh
 * flips or drops its row; malformed control records and assignment VINs cannot crash-loop the job; an LKS read
 * failure cannot block a HOLD; both jobs disable auto-generated UIDs (in the job-graph tests).
 */
public class OtaSyncHaltRobustnessTest {

    private static final long HALT_HOLD_ISSUED_AT = SavepointScenarios.haltWave2().holdIssuedAtMs;

    // ----------------------------------------------------------------- harnesses

    /** Fresh install-rule signals for every car. */
    static final class FreshSignals implements OtaSyncVinFunction.SignalReader {
        private static final long serialVersionUID = 1L;

        @Override
        public HashMap<Integer, Signal> signals(String vin) {
            HashMap<Integer, Signal> s = new HashMap<>();
            for (Integer id : OtaSyncProcessor.INSTALL_RULE_SIGNAL_IDS) {
                s.put(id, new Signal(50.0, NOW - 5_000L));
            }
            return s;
        }
    }

    /** An LKS throttle on every read. */
    static final class FailingSignals implements OtaSyncVinFunction.SignalReader {
        private static final long serialVersionUID = 1L;

        @Override
        public HashMap<Integer, Signal> signals(String vin) {
            throw new IllegalStateException("ProvisionedThroughputExceededException (test)");
        }
    }

    private static KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> vinHarness(
            OtaSyncVinFunction.SignalReader signals) throws Exception {
        KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h =
                SavepointScenarios.configure(new KeyedTwoInputStreamOperatorTestHarness<>(
                        new CoBroadcastWithKeyedOperator<>(new OtaSyncVinFunction("lks-vehicle-state", "us-west-2",
                                300_000L, 600_000L, "", "", new SavepointScenarios.NoCar(), signals),
                                Arrays.asList(OtaSyncVinFunction.CAMPAIGNS, OtaSyncVinFunction.CONTROL)),
                        new OtaSyncProcessor.CarKey(), null, Types.STRING, OtaTypes.KEYED_MAX_PARALLELISM, 1, 0));
        h.open();
        h.setProcessingTime(NOW);
        return h;
    }

    private static KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish>
            waveHarness() throws Exception {
        KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                SavepointScenarios.SyncWave.cast(new SavepointScenarios.SyncWave().harness());
        h.open();
        h.setProcessingTime(NOW);
        return h;
    }

    private static void broadcast(KeyedTwoInputStreamOperatorTestHarness<String, ?, Broadcast, ?> h, Broadcast b)
            throws Exception {
        h.processElement2(new StreamRecord<>(b));
    }

    private static void inventory(KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h,
            String vin) throws Exception {
        h.processElement1(new StreamRecord<>(CarEvent.inventory(vin, Collections.singletonMap("zcu-front", "1.0.0"))));
    }

    private static List<Candidate> checkin(
            KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h, String vin)
            throws Exception {
        h.setProcessingTime(NOW + 3_000L);
        h.processElement1(new StreamRecord<>(CarEvent.checkin(vin, NOW + 2_000L)));
        List<Candidate> out = new ArrayList<>();
        for (Object o : h.getOutput()) {
            if (o instanceof StreamRecord) {
                out.add((Candidate) ((StreamRecord<?>) o).getValue());
            }
        }
        h.getOutput().clear();
        return out;
    }

    private static List<OtaOffer> drainOffers(
            KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h)
            throws Exception {
        List<OtaOffer> out = new ArrayList<>();
        for (Object o : h.getOutput()) {
            if (o instanceof StreamRecord) {
                out.add(OtaOffer.parseFrom(((OtaOfferSink.Publish) ((StreamRecord<?>) o).getValue()).payload()));
            }
        }
        h.getOutput().clear();
        return out;
    }

    private static void assertHold(List<Candidate> out, String vin) {
        assertEquals("one checkin HOLD for " + vin + ": " + out, 1, out.size());
        Candidate c = out.get(0);
        assertTrue("HOLD, not a candidate", c.hold);
        assertEquals(vin, c.vin);
        assertEquals(2, c.wave);
        assertEquals("the halt's holdIssuedAtMs, never the checkin time", HALT_HOLD_ISSUED_AT, c.holdIssuedAtMs);
    }

    /** Row, both waves opened, inventory for V1 and V4, then the wave-2 halt. */
    private static void haltedSetup(KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h)
            throws Exception {
        broadcast(h, Broadcast.of(SavepointScenarios.row()));
        broadcast(h, Broadcast.of(SavepointScenarios.opened(1, WAVE1)));
        broadcast(h, Broadcast.of(SavepointScenarios.opened(2, WAVE2)));
        inventory(h, V1);
        inventory(h, V4);
        // Precondition: on the RUNNING row V1 (wave 1, not halted) is a candidate, so "no candidate" below is the
        // HALTED status at work, not a setup that never emits.
        List<Candidate> v1 = checkin(h, V1);
        assertEquals(1, v1.size());
        assertFalse(v1.get(0).hold);
        broadcast(h, Broadcast.of(SavepointScenarios.haltWave2()));
    }

    // --------------------------------------------------- 1. HALTED row / dropped row

    @Test
    public void refreshFlippingTheRowToHaltedStillYieldsTheHaltsHoldAndNoCandidate() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h =
                vinHarness(new FreshSignals())) {
            haltedSetup(h);
            // The status app set the row HALTED; the next refresh pass emits it with that status.
            broadcast(h, Broadcast.of(SavepointScenarios.row().withStatus(OtaSyncRecords.STATUS_HALTED)));

            assertHold(checkin(h, V4), V4);
            assertTrue("a HALTED row never yields a CANDIDATE", checkin(h, V1).isEmpty());
        }
    }

    @Test
    public void refreshDroppingTheRowStillYieldsTheHaltsHold() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h =
                vinHarness(new FreshSignals())) {
            haltedSetup(h);
            broadcast(h, Broadcast.removed(CID));

            assertHold(checkin(h, V4), V4);
            assertTrue("a dropped row never yields a CANDIDATE", checkin(h, V1).isEmpty());
            broadcast(h, Broadcast.removed(CID)); // the next pass removes it again: still kept for the halt
            assertHold(checkin(h, V4), V4);
        }
    }

    @Test
    public void aDroppedRowWithoutAHaltIsRemoved() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h =
                vinHarness(new FreshSignals())) {
            broadcast(h, Broadcast.of(SavepointScenarios.row()));
            inventory(h, V1);
            broadcast(h, Broadcast.removed(CID));
            assertTrue(checkin(h, V1).isEmpty());
        }
    }

    /** Which {@code status} values the refresh scan's filter selects (supports {@code #s = :v} and {@code IN}). */
    private static Set<String> scannedStatuses(ScanRequest scan) {
        String f = scan.filterExpression();
        assertEquals("status", scan.expressionAttributeNames().get("#s"));
        Matcher m = Pattern.compile("^#s\\s*(?:=\\s*(:\\w+)|IN\\s*\\(([^)]*)\\))$").matcher(f.trim());
        assertTrue("unsupported filter " + f, m.matches());
        Set<String> out = new HashSet<>();
        for (String ph : (m.group(1) != null ? m.group(1) : m.group(2)).split(",")) {
            out.add(scan.expressionAttributeValues().get(ph.trim()).s());
        }
        return out;
    }

    @Test
    public void refreshScansRunningAndHaltedRowsOnly() {
        assertEquals(new HashSet<>(Arrays.asList("RUNNING", "HALTED")),
                scannedStatuses(OtaSyncCampaignSource.scanRequest("cms-staging-ota-campaigns")));
    }

    @Test
    public void aHaltedItemFromTheScanBuildsANonAdmittingRowThatStillHolds() throws Exception {
        Map<String, AttributeValue> item = new HashMap<>();
        item.put("campaignId", AttributeValue.builder().s(CID).build());
        item.put("status", AttributeValue.builder().s("HALTED").build());
        Map<Integer, List<String>> waves = new HashMap<>();
        waves.put(1, WAVE1);
        waves.put(2, WAVE2);
        CampaignRow halted = OtaSyncRecords.campaignFromItem(item, waves, 600_000L);
        assertEquals("HALTED", halted.status);
        assertFalse(halted.isRunning());
        CampaignRow noStatus = OtaSyncRecords.campaignFromItem(Collections.singletonMap("campaignId",
                AttributeValue.builder().s(CID).build()), waves, 600_000L);
        assertFalse("a row without a status admits nothing", noStatus.isRunning());
    }

    @Test
    public void waveStageRefusesAdmissionForANonRunningRow() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                waveHarness()) {
            broadcast(h, Broadcast.of(SavepointScenarios.row().withStatus(OtaSyncRecords.STATUS_HALTED)));
            broadcast(h, Broadcast.of(SavepointScenarios.opened(1, WAVE1)));
            h.processElement1(new StreamRecord<>(SavepointScenarios.SyncWave.cand(V1, 1)));
            assertTrue("no offer from a HALTED row", drainOffers(h).isEmpty());
            // Same for an existing admission once the row leaves RUNNING.
            broadcast(h, Broadcast.of(SavepointScenarios.row()));
            h.processElement1(new StreamRecord<>(SavepointScenarios.SyncWave.cand(V1, 1)));
            assertEquals(1, drainOffers(h).size());
            broadcast(h, Broadcast.of(SavepointScenarios.row().withStatus(OtaSyncRecords.STATUS_GONE)));
            h.processElement1(new StreamRecord<>(SavepointScenarios.SyncWave.cand(V2, 1)));
            h.processElement1(new StreamRecord<>(SavepointScenarios.SyncWave.cand(V1, 1)));
            assertTrue("no admission or re-offer from a non-RUNNING row", drainOffers(h).isEmpty());
        }
    }

    // ------------------------------------------------------ 2. poison control records

    private static KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish>
            waveWithV1Admitted() throws Exception {
        KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h = waveHarness();
        broadcast(h, Broadcast.of(SavepointScenarios.row()));
        broadcast(h, Broadcast.of(SavepointScenarios.opened(1, WAVE1)));
        h.processElement1(new StreamRecord<>(SavepointScenarios.SyncWave.cand(V1, 1)));
        assertEquals(1, drainOffers(h).size());
        return h;
    }

    @Test
    public void campaignCancelledWithoutIssuedAtIsRefusedAndTheNextCancelStillWorks() throws Exception {
        Control zero = OtaSyncRecords.parseControl(
                "{\"type\":\"CampaignCancelled\",\"campaignId\":\"" + CID + "\",\"issuedAtMs\":0}");
        Control missing = OtaSyncRecords.parseControl(
                "{\"type\":\"CampaignCancelled\",\"campaignId\":\"" + CID + "\"}");
        assertNull("CampaignCancelled with issuedAtMs 0 must be refused at parse", zero);
        assertNull("CampaignCancelled without issuedAtMs must be refused at parse", missing);

        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                waveWithV1Admitted()) {
            // A record that bypassed the parser is still contained per car: no throw, no publish.
            broadcast(h, Broadcast.of(new Control(Control.CAMPAIGN_CANCELLED, CID, -1, 0L, 0, 0, null)));
            assertTrue(drainOffers(h).isEmpty());
            Control good = OtaSyncRecords.parseControl(
                    "{\"type\":\"CampaignCancelled\",\"campaignId\":\"" + CID + "\",\"issuedAtMs\":"
                            + (NOW + 9_000L) + "}");
            assertNotNull(good);
            broadcast(h, Broadcast.of(good));
            List<OtaOffer> out = drainOffers(h);
            assertEquals(1, out.size());
            assertEquals(OfferAction.OFFER_ACTION_CANCEL, out.get(0).getAction());
            assertEquals(NOW + 9_000L, out.get(0).getIssuedAtMs());
        }
    }

    @Test
    public void badHoldVinsAreDroppedAndCountedAtParseAndTheGoodOnesStillGetAHold() throws Exception {
        CountingMetrics m = new CountingMetrics();
        Control halt = OtaSyncRecords.parseControl("{\"type\":\"WaveHalted\",\"campaignId\":\"" + CID
                + "\",\"wave\":2,\"decidedAtMs\":" + (NOW + 500L) + ",\"holdIssuedAtMs\":" + HALT_HOLD_ISSUED_AT
                + ",\"holdVins\":[\"MRDN/0000000001\",\"MRDN+1\",\"MRDN#1\",\"MRDN \\u00e91\",\"\",\"" + V5 + "\"]}",
                m);
        assertNotNull(halt);
        assertEquals(Collections.singletonList(V5), halt.holdVins);
        assertEquals(5, m.get(OtaSyncMetrics.CONTROL_VIN_DROPPED));

        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                waveHarness()) {
            broadcast(h, Broadcast.of(halt));
            List<OtaOffer> out = drainOffers(h);
            assertEquals(1, out.size());
            assertEquals(OfferAction.OFFER_ACTION_HOLD, out.get(0).getAction());
            assertEquals(OtaOfferIds.of(CID, 2, V5), out.get(0).getOfferId());
        }
    }

    @Test
    public void aBadVinThatBypassedTheParserCannotStopTheOtherHoldsOrTheNextRecord() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                waveHarness()) {
            broadcast(h, Broadcast.of(new Control(Control.WAVE_HALTED, CID, 2, 0L, NOW + 500L, HALT_HOLD_ISSUED_AT,
                    null, Arrays.asList("MRDN/bad", V5, "VIN\u00e9", V4))));
            List<OtaOffer> out = drainOffers(h);
            assertEquals(2, out.size());
            assertEquals(OtaOfferIds.of(CID, 2, V5), out.get(0).getOfferId());
            assertEquals(OtaOfferIds.of(CID, 2, V4), out.get(1).getOfferId());
            // The next good record is processed.
            broadcast(h, Broadcast.of(SavepointScenarios.row()));
            broadcast(h, Broadcast.of(SavepointScenarios.opened(1, WAVE1)));
            h.processElement1(new StreamRecord<>(SavepointScenarios.SyncWave.cand(V1, 1)));
            assertEquals(OfferAction.OFFER_ACTION_OFFER, drainOffers(h).get(0).getAction());
        }
    }

    @Test
    public void badAssignmentVinsAreDroppedAndCounted() throws Exception {
        CountingMetrics m = new CountingMetrics();
        List<String> vins = OtaSyncRecords.parseAssignment(
                ("[\"" + V1 + "\",\"MRDN/x\",\"MRDN#x\",\"" + V2 + "\"]").getBytes("UTF-8"), m);
        assertEquals(Arrays.asList(V1, V2), vins);
        assertEquals(2, m.get(OtaSyncMetrics.CONTROL_VIN_DROPPED));
        assertTrue(OtaSyncRecords.validVin(V1));
        assertFalse(OtaSyncRecords.validVin("MRDN\u00001"));
        assertFalse(OtaSyncRecords.validVin(null));
    }

    // ------------------------------------------------------------ 3. LKS read failure

    @Test
    public void lksReadFailureStillHoldsAHaltedWaveAndRefusesCandidates() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h =
                vinHarness(new FailingSignals())) {
            broadcast(h, Broadcast.of(SavepointScenarios.row()));
            broadcast(h, Broadcast.of(SavepointScenarios.opened(1, WAVE1)));
            broadcast(h, Broadcast.of(SavepointScenarios.opened(2, WAVE2)));
            broadcast(h, Broadcast.of(SavepointScenarios.haltWave2()));
            inventory(h, V1);
            inventory(h, V4);

            assertHold(checkin(h, V4), V4);
            assertTrue("unknown signals fail closed (RULES_UNKNOWN), no candidate", checkin(h, V1).isEmpty());
            assertHold(checkin(h, V4), V4); // and the job keeps processing
        }
    }
}
