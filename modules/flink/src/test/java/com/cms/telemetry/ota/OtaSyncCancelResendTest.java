// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static com.cms.telemetry.ota.SavepointScenarios.CID;
import static com.cms.telemetry.ota.SavepointScenarios.NOW;
import static com.cms.telemetry.ota.SavepointScenarios.V1;
import static com.cms.telemetry.ota.SavepointScenarios.V2;
import static com.cms.telemetry.ota.SavepointScenarios.V4;
import static com.cms.telemetry.ota.SavepointScenarios.V9;
import static com.cms.telemetry.ota.SavepointScenarios.WAVE1;
import static com.cms.telemetry.ota.SavepointScenarios.WAVE2;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import org.apache.flink.api.common.typeinfo.TypeInformation;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.streaming.api.operators.co.CoBroadcastWithKeyedOperator;
import org.apache.flink.streaming.runtime.streamrecord.StreamRecord;
import org.apache.flink.streaming.util.KeyedTwoInputStreamOperatorTestHarness;
import org.junit.Test;

import com.cms.telemetry.ota.OtaSyncProcessor.Campaign;
import com.cms.telemetry.ota.OtaSyncProcessor.CarState;
import com.cms.telemetry.ota.OtaSyncProcessor.Kind;
import com.cms.telemetry.ota.OtaSyncProcessor.Outcome;
import com.cms.telemetry.ota.OtaSyncProcessor.Signal;
import com.cms.telemetry.ota.OtaSyncProcessor.VinStage;
import com.cms.telemetry.ota.OtaSyncRecords.Broadcast;
import com.cms.telemetry.ota.OtaSyncRecords.CampaignRow;
import com.cms.telemetry.ota.OtaSyncRecords.Candidate;
import com.cms.telemetry.ota.OtaSyncRecords.CarEvent;
import com.cms.telemetry.ota.OtaSyncRecords.Control;
import com.meridian.ota.v1.OfferAction;
import com.meridian.ota.v1.OtaOffer;

import software.amazon.awssdk.services.dynamodb.model.ScanRequest;

/**
 * Group 5 security cycle 1 W1 (flink-sync): a cancelled campaign is treated like a halted wave at checkin. Every
 * checkin of a car in its assignment, admitted or not, yields {@code CANCEL} with the {@code CampaignCancelled}
 * record's {@code issuedAtMs} and the {@code OtaOfferIds.of} id, ahead of {@code HOLD}, terminal and not-applicable;
 * the refresh keeps CANCELLED rows; a cancelled campaign is never offered again.
 */
public class OtaSyncCancelResendTest {

    private static final long CANCEL_AT = NOW + 10_000L;

    private static Control cancel() {
        return OtaSyncRecords.parseControl(
                "{\"type\":\"CampaignCancelled\",\"campaignId\":\"" + CID + "\",\"issuedAtMs\":" + CANCEL_AT + "}");
    }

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

    private static KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> vinHarness()
            throws Exception {
        KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h =
                SavepointScenarios.configure(new KeyedTwoInputStreamOperatorTestHarness<>(
                        new CoBroadcastWithKeyedOperator<>(new OtaSyncVinFunction("lks-vehicle-state", "us-west-2",
                                300_000L, 600_000L, "", "", new SavepointScenarios.NoCar(), new FreshSignals()),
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

    private static void assertCancel(List<Candidate> out, String vin, int wave) {
        assertEquals("one checkin CANCEL for " + vin + ": " + out, 1, out.size());
        Candidate c = out.get(0);
        assertTrue("CANCEL, not a HOLD or a candidate", c.isCancel());
        assertEquals(vin, c.vin);
        assertEquals(CID, c.campaignId);
        assertEquals(wave, c.wave);
        assertEquals("the record's issuedAtMs, never the checkin time", CANCEL_AT, c.cancelIssuedAtMs());
    }

    private static void assertCancelOffer(List<OtaOffer> out, String vin, int wave) {
        assertEquals("one CANCEL publish for " + vin + ": " + out, 1, out.size());
        OtaOffer o = out.get(0);
        assertEquals(OfferAction.OFFER_ACTION_CANCEL, o.getAction());
        assertEquals(CANCEL_AT, o.getIssuedAtMs());
        assertEquals(OtaOfferIds.of(CID, wave, vin), o.getOfferId());
    }

    // ------------------------------------------------- (a) cancelled RUNNING campaign

    @Test
    public void carOfACancelledRunningCampaignGetsCancelAtEveryCheckin() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h = vinHarness()) {
            broadcast(h, Broadcast.of(SavepointScenarios.row()));
            broadcast(h, Broadcast.of(SavepointScenarios.opened(1, WAVE1)));
            inventory(h, V1);
            // Precondition: before the cancel V1 is a candidate, so the CANCEL below is the cancel at work.
            List<Candidate> before = checkin(h, V1);
            assertEquals(1, before.size());
            assertFalse(before.get(0).hold);

            broadcast(h, Broadcast.of(cancel()));
            assertCancel(checkin(h, V1), V1, 1);
            assertCancel(checkin(h, V1), V1, 1);
            // V2 has no inventory (not applicable): CANCEL still wins.
            assertCancel(checkin(h, V2), V2, 1);
            // The row disappearing from the refresh keeps it while the cancel is stored.
            broadcast(h, Broadcast.removed(CID));
            assertCancel(checkin(h, V1), V1, 1);
        }
    }

    @Test
    public void waveStagePublishesTheCheckinCancelForAdmittedAndNeverAdmittedCars() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                waveHarness()) {
            broadcast(h, Broadcast.of(SavepointScenarios.row()));
            broadcast(h, Broadcast.of(SavepointScenarios.opened(1, WAVE1)));
            h.processElement1(new StreamRecord<>(SavepointScenarios.SyncWave.cand(V1, 1)));
            assertEquals(1, drainOffers(h).size()); // V1 admitted
            broadcast(h, Broadcast.of(cancel()));
            assertCancelOffer(drainOffers(h), V1, 1); // the record's one-time CANCEL

            h.processElement1(new StreamRecord<>(Candidate.cancel(V1, CID, 1, CANCEL_AT)));
            assertCancelOffer(drainOffers(h), V1, 1);
            h.processElement1(new StreamRecord<>(Candidate.cancel(V1, CID, 1, CANCEL_AT)));
            assertCancelOffer(drainOffers(h), V1, 1);
            // V2 was never admitted: still CANCEL.
            h.processElement1(new StreamRecord<>(Candidate.cancel(V2, CID, 1, CANCEL_AT)));
            assertCancelOffer(drainOffers(h), V2, 1);
        }
    }

    // --------------------------------------------- (b) halted, then cancelled

    @Test
    public void carOfAHaltedThenCancelledWaveGetsCancelNotHold() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h = vinHarness()) {
            broadcast(h, Broadcast.of(SavepointScenarios.row()));
            broadcast(h, Broadcast.of(SavepointScenarios.opened(2, WAVE2)));
            inventory(h, V4);
            broadcast(h, Broadcast.of(SavepointScenarios.haltWave2()));
            // Precondition: the halt alone yields HOLD.
            List<Candidate> held = checkin(h, V4);
            assertEquals(1, held.size());
            assertTrue(held.get(0).hold);
            assertFalse(held.get(0).isCancel());

            broadcast(h, Broadcast.of(SavepointScenarios.row().withStatus(OtaSyncRecords.STATUS_HALTED)));
            broadcast(h, Broadcast.of(cancel()));
            assertCancel(checkin(h, V4), V4, 2);
            assertCancel(checkin(h, V4), V4, 2);
        }
    }

    @Test
    public void vinStageCancelTakesPrecedenceOverHoldTerminalAndNotApplicable() {
        VinStage stage = new VinStage(new OtaWaveAdmissionTest.CountingMetrics());
        CampaignRow row = SavepointScenarios.row();
        Campaign c = new Campaign(CID, row.fromVersions, row.assignment(), false, 600_000L, false);
        c = stage.onWaveHalted(c, 2, NOW + 1_500L);
        c = stage.onCampaignCancelled(c, CANCEL_AT);
        CarState terminal = new CarState(Collections.singletonMap("zcu-front", "1.0.0"),
                Collections.singleton(CID), null, null);
        CarState notApplicable = new CarState(Collections.singletonMap("zcu-front", "0.9.0"),
                Collections.<String>emptySet(), null, null);
        for (CarState car : Arrays.asList(terminal, notApplicable)) {
            for (String vin : Arrays.asList(V1, V4)) {
                List<Outcome> out = stage.onCheckin(vin, NOW, NOW, car, Collections.singletonList(c));
                assertEquals(1, out.size());
                assertEquals("CANCEL for " + vin, Kind.CANCEL, out.get(0).kind);
                assertEquals(Long.valueOf(CANCEL_AT), out.get(0).cancelIssuedAtMs);
                assertEquals(OtaOfferIds.of(CID, row.assignment().get(vin), vin), out.get(0).offerId());
            }
        }
        // An older replayed cancel never lowers the stored time.
        assertEquals(Long.valueOf(CANCEL_AT), stage.onCampaignCancelled(c, CANCEL_AT - 1).cancelIssuedAtMs);
    }

    // ------------------------------------------------- (c) stateless start

    @Test
    public void statelessStartWithOnlyTheCancelReplayedYieldsCancel() throws Exception {
        CampaignRow cancelledRow = SavepointScenarios.row().withStatus(OtaSyncCampaignSource.STATUS_CANCELLED);
        try (KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h = vinHarness()) {
            // A fresh job: no keyed state, no inventory, no WaveOpened; the compacted topic replays the cancel and
            // the refresh's CANCELLED scan emits the row.
            broadcast(h, Broadcast.of(cancel()));
            broadcast(h, Broadcast.of(cancelledRow));
            List<Candidate> v4 = checkin(h, V4);
            assertCancel(v4, V4, 2);
            assertCancel(checkin(h, V1), V1, 1);

            try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> w =
                    waveHarness()) {
                broadcast(w, Broadcast.of(cancel()));
                broadcast(w, Broadcast.of(cancelledRow));
                assertTrue("no admission state: the replayed record alone sends nothing", drainOffers(w).isEmpty());
                w.processElement1(new StreamRecord<>(v4.get(0)));
                assertCancelOffer(drainOffers(w), V4, 2);
            }
        }
    }

    @Test
    public void cancelCandidateSurvivesTheCandidateCodec() throws Exception {
        Candidate back = OtaStateCodecRoundTripTest.roundTrip(TypeInformation.of(Candidate.class),
                Candidate.cancel(V4, CID, 2, CANCEL_AT));
        assertTrue(back.isCancel());
        assertEquals(CANCEL_AT, back.cancelIssuedAtMs());
        assertEquals(V4, back.vin);
        assertEquals(2, back.wave);
        assertFalse("a HOLD is not a CANCEL", new Candidate(V4, CID, 2, true, NOW).isCancel());
    }

    // ------------------------------------------------- (d) not in the assignment

    @Test
    public void carNotInTheAssignmentGetsNothingForTheCancelledCampaign() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h = vinHarness()) {
            broadcast(h, Broadcast.of(SavepointScenarios.row()));
            broadcast(h, Broadcast.of(cancel()));
            inventory(h, V9);
            assertTrue(checkin(h, V9).isEmpty());
            assertCancel(checkin(h, V1), V1, 1); // the same setup does cancel a car in the assignment
        }
    }

    // ------------------------------------------------- (e) refresh and re-offer

    /** Which {@code status} values a scan's filter selects ({@code #s = :v} or {@code #s IN (...)}). */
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
    public void refreshPassScansCancelledRowsToo() {
        Set<String> all = new HashSet<>();
        for (ScanRequest s : OtaSyncCampaignSource.scanRequests("cms-staging-ota-campaigns")) {
            assertEquals("cms-staging-ota-campaigns", s.tableName());
            all.addAll(scannedStatuses(s));
        }
        assertEquals(new HashSet<>(Arrays.asList("RUNNING", "HALTED", "CANCELLED")), all);
    }

    @Test
    public void noOfferForACancelledCampaignAfterARefresh() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h = vinHarness()) {
            broadcast(h, Broadcast.of(SavepointScenarios.row()));
            broadcast(h, Broadcast.of(SavepointScenarios.opened(1, WAVE1)));
            inventory(h, V1);
            broadcast(h, Broadcast.of(cancel()));
            // A refresh pass emits the row again, stale RUNNING or CANCELLED: the car gets CANCEL, never a candidate.
            broadcast(h, Broadcast.of(SavepointScenarios.row()));
            assertCancel(checkin(h, V1), V1, 1);
            broadcast(h, Broadcast.of(SavepointScenarios.row().withStatus(OtaSyncCampaignSource.STATUS_CANCELLED)));
            assertCancel(checkin(h, V1), V1, 1);
        }
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> w =
                waveHarness()) {
            broadcast(w, Broadcast.of(SavepointScenarios.row()));
            broadcast(w, Broadcast.of(SavepointScenarios.opened(1, WAVE1)));
            broadcast(w, Broadcast.of(cancel()));
            broadcast(w, Broadcast.of(SavepointScenarios.row()));
            w.processElement1(new StreamRecord<>(SavepointScenarios.SyncWave.cand(V1, 1)));
            w.processElement1(new StreamRecord<>(SavepointScenarios.SyncWave.cand(V2, 1)));
            broadcast(w, Broadcast.of(SavepointScenarios.row().withStatus(OtaSyncCampaignSource.STATUS_CANCELLED)));
            w.processElement1(new StreamRecord<>(SavepointScenarios.SyncWave.cand(V1, 1)));
            for (OtaOffer o : drainOffers(w)) {
                assertFalse("no OFFER or RESUME for a cancelled campaign: " + o,
                        o.getAction() == OfferAction.OFFER_ACTION_OFFER
                                || o.getAction() == OfferAction.OFFER_ACTION_RESUME);
            }
        }
    }
}
