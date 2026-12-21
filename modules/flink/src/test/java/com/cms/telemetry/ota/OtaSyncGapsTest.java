// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertSame;
import static org.junit.Assert.assertTrue;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

import org.apache.flink.api.common.functions.util.ListCollector;
import org.junit.Test;

import com.cms.telemetry.ota.OtaSyncProcessor.Campaign;
import com.cms.telemetry.ota.OtaSyncProcessor.CarState;
import com.cms.telemetry.ota.OtaSyncProcessor.Kind;
import com.cms.telemetry.ota.OtaSyncProcessor.Signal;
import com.cms.telemetry.ota.OtaSyncProcessor.VinStage;
import com.cms.telemetry.ota.OtaSyncRecords.Broadcast;
import com.cms.telemetry.ota.OtaSyncRecords.CampaignRow;
import com.cms.telemetry.ota.OtaSyncRecords.Control;
import com.cms.telemetry.ota.OtaWaveAdmissionTest.CountingMetrics;
import com.meridian.ota.v1.OfferAction;
import com.meridian.ota.v1.OtaOffer;

import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

/** T5.4f: CANCEL offers, WaveHalted.holdVins, CohortUpdated on the record, registry timeZone, terminal states. */
public class OtaSyncGapsTest {

    private static final String CID = "camp-1";
    private static final long NOW = 1_765_000_000_000L;

    private static WaveAdmission admitted(String... vins) {
        WaveAdmission adm = new WaveAdmission(CID, 2, 20.0, 10, 10, new CountingMetrics());
        adm.open(1_000L);
        long t = 1_500L;
        for (String vin : vins) {
            assertEquals(WaveAdmission.Decision.ADMITTED, adm.offer(vin, t++));
        }
        return adm;
    }

    private static OtaOffer parse(OtaOfferSink.Publish p) throws Exception {
        return OtaOffer.parseFrom(p.payload());
    }

    private static List<String> things(List<OtaOfferSink.Publish> out) {
        List<String> t = new ArrayList<>();
        for (OtaOfferSink.Publish p : out) {
            t.add(p.thingName);
        }
        return t;
    }

    // ------------------------------------------------------------------ 1. CANCEL

    @Test
    public void campaignCancelledSendsOneCancelToEveryAdmittedCarWithTheRecordsIssuedAt() throws Exception {
        WaveAdmission adm = admitted("VIN-A", "VIN-B");
        Control cancel = OtaSyncRecords.parseControl(
                "{\"type\":\"CampaignCancelled\",\"campaignId\":\"camp-1\",\"issuedAtMs\":7000}");
        assertNotNull(cancel);

        List<OtaOfferSink.Publish> out = OtaSyncWaveFunction.cancelOffers(adm, cancel);

        assertEquals(Arrays.asList(OtaSyncRecords.thingNameFor("VIN-A"), OtaSyncRecords.thingNameFor("VIN-B")),
                things(out));
        for (int i = 0; i < out.size(); i++) {
            OtaOffer o = parse(out.get(i));
            assertEquals(OfferAction.OFFER_ACTION_CANCEL, o.getAction());
            assertEquals(7000L, o.getIssuedAtMs());
            assertEquals(OtaOfferIds.of(CID, 2, i == 0 ? "VIN-A" : "VIN-B"), o.getOfferId());
        }
    }

    @Test
    public void campaignCancelledReplayEmitsNothingNew() {
        WaveAdmission adm = admitted("VIN-A");
        Control cancel = new Control(Control.CAMPAIGN_CANCELLED, CID, -1, 7000L, 0, 0, null);
        assertEquals(1, OtaSyncWaveFunction.cancelOffers(adm, cancel).size());
        assertTrue(OtaSyncWaveFunction.cancelOffers(adm, cancel).isEmpty());
    }

    @Test
    public void cancelledWaveAdmitsNothingAfterwardsAndNeverReopens() {
        WaveAdmission adm = admitted("VIN-A");
        OtaSyncWaveFunction.cancelOffers(adm, new Control(Control.CAMPAIGN_CANCELLED, CID, -1, 7000L, 0, 0, null));
        assertEquals(WaveAdmission.Decision.REFUSED_WAVE_CLOSED, adm.offer("VIN-NEW", 9_000L));
        assertEquals(WaveAdmission.Decision.REFUSED_WAVE_CLOSED, adm.offer("VIN-A", 9_000L));
        adm.onWaveOpened(Long.MAX_VALUE, 10_000L);
        assertEquals(WaveAdmission.Decision.REFUSED_WAVE_CLOSED, adm.offer("VIN-NEW", 11_000L));
        assertTrue(adm.isCancelled());
    }

    // --------------------------------------------------------------- 2. holdVins

    @Test
    public void parseControlReadsWaveHaltedHoldVins() {
        Control c = OtaSyncRecords.parseControl("{\"type\":\"WaveHalted\",\"campaignId\":\"camp-1\",\"wave\":2,"
                + "\"decidedAtMs\":2000,\"holdIssuedAtMs\":2100,\"reason\":\"x\",\"holdVins\":[\"VIN-A\",\"VIN-B\"]}");
        assertNotNull(c);
        assertEquals(Arrays.asList("VIN-A", "VIN-B"), c.holdVins);
        Control none = OtaSyncRecords.parseControl("{\"type\":\"WaveHalted\",\"campaignId\":\"camp-1\",\"wave\":2,"
                + "\"decidedAtMs\":2000,\"holdIssuedAtMs\":2100}");
        assertEquals(Collections.emptyList(), none.holdVins);
    }

    @Test
    public void holdVinsGetAHoldWithTheHaltsIssuedAtEvenWithoutAnAdmission() throws Exception {
        Control halt = new Control(Control.WAVE_HALTED, CID, 2, 0, 2000L, 2100L, null,
                Arrays.asList("VIN-A", "VIN-B"));

        List<OtaOfferSink.Publish> out = OtaSyncWaveFunction.holdVinsHolds(halt, null, Collections.emptySet());

        assertEquals(Arrays.asList(OtaSyncRecords.thingNameFor("VIN-A"), OtaSyncRecords.thingNameFor("VIN-B")),
                things(out));
        for (OtaOfferSink.Publish p : out) {
            OtaOffer o = parse(p);
            assertEquals(OfferAction.OFFER_ACTION_HOLD, o.getAction());
            assertEquals(2100L, o.getIssuedAtMs());
        }
    }

    @Test
    public void aVinAlreadyHeldForTheHaltGetsNothingNew() throws Exception {
        WaveAdmission adm = admitted("VIN-EARLY", "VIN-LATE");
        // VIN-LATE was admitted after decidedAt (1500 < 1501): revoked by the halt itself.
        Control halt = new Control(Control.WAVE_HALTED, CID, 2, 0, 1500L, 2100L, null,
                Arrays.asList("VIN-EARLY", "VIN-LATE"));
        Set<String> revoked = new HashSet<>();
        for (OtaOfferSink.Publish p : OtaSyncWaveFunction.revocationHolds(adm, halt, 9_000L)) {
            revoked.add(OtaSyncRecords.vinFor(p.thingName));
        }
        assertEquals(Collections.singleton("VIN-LATE"), revoked);

        List<OtaOfferSink.Publish> out = OtaSyncWaveFunction.holdVinsHolds(halt, null, revoked);
        assertEquals(Collections.singletonList(OtaSyncRecords.thingNameFor("VIN-EARLY")), things(out));

        // Replay of the same halt (already stored): nothing new.
        assertTrue(OtaSyncWaveFunction.holdVinsHolds(halt, halt, Collections.emptySet()).isEmpty());
        // A newer halt for the wave is a new halt: its holdVins are sent.
        Control newer = new Control(Control.WAVE_HALTED, CID, 2, 0, 3000L, 3100L, null,
                Collections.singletonList("VIN-EARLY"));
        assertEquals(1, OtaSyncWaveFunction.holdVinsHolds(newer, halt, Collections.emptySet()).size());
    }

    // ---------------------------------------------------------- 3. CohortUpdated

    private static CampaignRow row(boolean lateJoiners, String... wave1Vins) {
        Map<Integer, List<String>> waveVins = new HashMap<>();
        waveVins.put(1, Arrays.asList(wave1Vins));
        return new CampaignRow(CID, null, Collections.singletonMap("zcu-front", "1.0.0"), Collections.emptyMap(),
                waveVins, lateJoiners, 0, OtaSyncProcessor.DEFAULT_SIGNAL_FRESHNESS_MS, false);
    }

    @Test
    public void cohortUpdatedReloadsTheAssignmentOnTheRecord() {
        List<String> loaded = new ArrayList<>();
        OtaSyncCohortReload reload = new OtaSyncCohortReload(cid -> {
            loaded.add(cid);
            return row(true, "VIN-A", "VIN-LATE");
        });
        Broadcast cohort = Broadcast.of(OtaSyncRecords.parseControl(
                "{\"type\":\"CohortUpdated\",\"campaignId\":\"camp-1\",\"issuedAtMs\":5000}"));
        List<Broadcast> out = new ArrayList<>();

        reload.flatMap(cohort, new ListCollector<>(out));

        assertEquals(Collections.singletonList(CID), loaded);
        assertEquals(2, out.size());
        assertSame(cohort, out.get(0));
        assertNotNull(out.get(1).campaign);
        assertEquals(Integer.valueOf(1), out.get(1).campaign.assignment().get("VIN-LATE"));
    }

    @Test
    public void cohortReloadEmitsNothingExtraForOtherRecordsFrozenCohortsOrStoppedCampaigns() {
        OtaSyncCohortReload frozen = new OtaSyncCohortReload(cid -> row(false, "VIN-A", "VIN-LATE"));
        OtaSyncCohortReload stopped = new OtaSyncCohortReload(cid -> null);
        OtaSyncCohortReload failing = new OtaSyncCohortReload(cid -> {
            throw new IllegalStateException("boom");
        });
        Broadcast cohort = Broadcast.of(new Control(Control.COHORT_UPDATED, CID, -1, 5000L, 0, 0, null));
        assertNull(frozen.reload(cohort));
        assertNull(stopped.reload(cohort));
        assertNull(failing.reload(cohort));
        OtaSyncCohortReload late = new OtaSyncCohortReload(cid -> row(true, "VIN-A"));
        assertNull(late.reload(Broadcast.of(new Control(Control.WAVE_READY, CID, 1, 5000L, 0, 0, null))));
        assertNull(late.reload(Broadcast.of(row(true, "VIN-A"))));
    }

    // --------------------------------------------------------------- 4. timeZone

    @Test
    public void registryTimeZoneIsKeptOnlyWhenItIsAValidIanaZone() {
        assertEquals("Europe/Berlin", OtaSyncVinFunction.validTimeZone("Europe/Berlin"));
        assertEquals("America/New_York", OtaSyncVinFunction.validTimeZone("America/New_York"));
        assertNull(OtaSyncVinFunction.validTimeZone("Not/AZone"));
        assertNull(OtaSyncVinFunction.validTimeZone("+02:00"));
        assertNull(OtaSyncVinFunction.validTimeZone(""));
        assertNull(OtaSyncVinFunction.validTimeZone(null));
        assertEquals("Europe/Berlin", OtaSyncVinFunction.timeZoneFrom(
                Collections.singletonMap("timeZone", AttributeValue.builder().s("Europe/Berlin").build())));
        assertNull(OtaSyncVinFunction.timeZoneFrom(Collections.emptyMap()));
        assertNull(OtaSyncVinFunction.timeZoneFrom(null));
    }

    private static Map<Integer, Signal> freshSignals() {
        Map<Integer, Signal> s = new HashMap<>();
        for (int id : OtaSyncProcessor.INSTALL_RULE_SIGNAL_IDS) {
            s.put(id, new Signal(1.0, NOW - 5_000));
        }
        return s;
    }

    private static Kind decide(String rawTimeZone, Set<String> terminal) {
        Campaign c = new Campaign(CID, Collections.singletonMap("zcu-front", "1.0.0"),
                Collections.singletonMap("VIN-A", 1), false, OtaSyncProcessor.DEFAULT_SIGNAL_FRESHNESS_MS, true);
        CarState car = new CarState(Collections.singletonMap("zcu-front", "1.0.0"), terminal, freshSignals(),
                OtaSyncVinFunction.validTimeZone(rawTimeZone));
        return new VinStage(new CountingMetrics()).onCheckin("VIN-A", NOW, NOW, car, Collections.singletonList(c))
                .get(0).kind;
    }

    @Test
    public void installWindowCampaignUsesTheRegistryTimeZoneAndRefusesAnInvalidOne() {
        assertEquals(Kind.CANDIDATE, decide("Europe/Berlin", new HashSet<>()));
        assertEquals(Kind.REFUSED_RULES_UNKNOWN, decide("Not/AZone", new HashSet<>()));
        assertEquals(Kind.REFUSED_RULES_UNKNOWN, decide(null, new HashSet<>()));
    }

    // -------------------------------------------------------- 5. terminal states

    private static Map<String, AttributeValue> status(String cid, String state) {
        Map<String, AttributeValue> m = new HashMap<>();
        m.put("vin", AttributeValue.builder().s("VIN-A").build());
        m.put("campaignId", AttributeValue.builder().s(cid).build());
        m.put("state", AttributeValue.builder().s(state).build());
        return m;
    }

    @Test
    public void terminalCampaignsComeFromTheVehicleStatusRows() {
        Set<String> t = OtaSyncVinFunction.terminalFrom(Arrays.asList(status("c-installed", "INSTALLED"),
                status("c-rolled", "ROLLED_BACK"), status("c-failed", "FAILED"), status("c-cancel", "CANCELLED"),
                status("c-dl", "DOWNLOADING"), status("c-held", "HELD")));
        assertEquals(new HashSet<>(Arrays.asList("c-installed", "c-rolled", "c-failed", "c-cancel")), t);
        assertEquals(Kind.SKIPPED_TERMINAL,
                decide("Europe/Berlin", OtaSyncVinFunction.terminalFrom(
                        Collections.singletonList(status(CID, "INSTALLED")))));
        assertEquals(Kind.CANDIDATE,
                decide("Europe/Berlin", OtaSyncVinFunction.terminalFrom(
                        Collections.singletonList(status(CID, "STAGED")))));
    }
}
