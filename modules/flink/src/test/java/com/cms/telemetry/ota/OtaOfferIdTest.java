// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNotEquals;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import java.nio.charset.StandardCharsets;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

import org.junit.Test;

import com.cms.telemetry.ota.OtaSyncProcessor.Campaign;
import com.cms.telemetry.ota.OtaSyncProcessor.CarState;
import com.cms.telemetry.ota.OtaSyncProcessor.Kind;
import com.cms.telemetry.ota.OtaSyncProcessor.Outcome;
import com.cms.telemetry.ota.OtaSyncProcessor.Signal;
import com.cms.telemetry.ota.OtaSyncProcessor.VinStage;
import com.cms.telemetry.ota.OtaWaveAdmissionTest.CountingMetrics;
import com.cms.telemetry.ota.WaveAdmission.Decision;
import com.cms.telemetry.ota.WaveAdmission.Revocation;

/**
 * D31 cloud obligation (security cycle 2 W3): every {@code offerId} either OTA app builds (offer, re-offer, revocation
 * HOLD, checkin HOLD) is ASCII, at most 64 bytes and deterministic per {@code (campaignId, wave, vin)}; a HOLD names the
 * id the car's OFFER carried. Red until T5.3/T5.4.
 */
public class OtaOfferIdTest {

    private static final String VIN = "MRDN0000000000001";
    private static final long NOW = 1_765_000_000_000L;
    /** The longest campaignId CMS accepts (64 ASCII bytes); a naive {@code cid#wave#vin} concatenation overflows. */
    private static final String MAX_CID = repeat('c', OtaOfferIds.MAX_BYTES);

    private static String repeat(char c, int n) {
        StringBuilder b = new StringBuilder(n);
        for (int i = 0; i < n; i++) {
            b.append(c);
        }
        return b.toString();
    }

    private static void assertBoundedAscii(String id) {
        assertTrue("offerId is empty: " + id, id != null && !id.isEmpty());
        byte[] bytes = id.getBytes(StandardCharsets.UTF_8);
        assertTrue("offerId over 64 bytes (" + bytes.length + "): " + id, bytes.length <= OtaOfferIds.MAX_BYTES);
        for (byte b : bytes) {
            assertTrue("offerId not printable ASCII: " + id, b >= 0x21 && b <= 0x7e);
        }
    }

    // ------------------------------------------------------------------ builder

    @Test
    public void offerIdIsBoundedAsciiAtTheLongestInputs() {
        for (String cid : new String[] {"camp-1", MAX_CID, "0123e4567-e89b-12d3-a456-4266141740ab"}) {
            for (int wave : new int[] {1, 99, Integer.MAX_VALUE}) {
                assertBoundedAscii(OtaOfferIds.of(cid, wave, VIN));
            }
        }
    }

    @Test
    public void offerIdIsDeterministic() {
        assertEquals(OtaOfferIds.of(MAX_CID, 3, VIN), OtaOfferIds.of(MAX_CID, 3, VIN));
        assertEquals(OtaOfferIds.of(new String("camp-1".toCharArray()), 1, new String(VIN.toCharArray())),
                OtaOfferIds.of("camp-1", 1, VIN));
    }

    @Test
    public void distinctInputsGiveDistinctOfferIds() {
        Set<String> seen = new HashSet<>();
        String[] cids = {"camp-1", "camp-2", MAX_CID, MAX_CID.substring(1) + "d", "camp-1#1"};
        String[] vins = {VIN, "MRDN0000000000002", "1#MRDN000000000001"};
        for (String cid : cids) {
            for (int wave = 1; wave <= 3; wave++) {
                for (String vin : vins) {
                    assertTrue("collision at " + cid + "/" + wave + "/" + vin, seen.add(OtaOfferIds.of(cid, wave, vin)));
                }
            }
        }
        // Unseparated concatenation collides here ("camp-1"+11+V == "camp-11"+1+V); the encoding must not.
        assertNotEquals(OtaOfferIds.of("camp-1", 11, VIN), OtaOfferIds.of("camp-11", 1, VIN));
        assertNotEquals(OtaOfferIds.of("camp-1", 1, "1" + VIN), OtaOfferIds.of("camp-1", 11, VIN));
    }

    @Test
    public void overlongOrNonAsciiCampaignIdIsRejected() {
        for (String cid : new String[] {MAX_CID + "c", "camp-\u00e9", ""}) {
            try {
                OtaOfferIds.of(cid, 1, VIN);
                fail("accepted campaignId " + cid);
            } catch (IllegalArgumentException expected) {
                // fail closed: CMS never mints such an id (services/ota create_campaign refuses it)
            }
        }
    }

    // ---------------------------------------------------- every emitter uses it

    @Test
    public void offerAndReOfferCarryTheSameBuiltId() {
        WaveAdmission w = new WaveAdmission(MAX_CID, 2, 100.0, 10, 10, new CountingMetrics());
        w.open(NOW);
        assertEquals(Decision.ADMITTED, w.offer(VIN, NOW));
        String first = w.offerIdFor(VIN);
        assertEquals(Decision.REOFFER, w.offer(VIN, NOW + 60_000));
        assertEquals(first, w.offerIdFor(VIN));
        assertEquals(OtaOfferIds.of(MAX_CID, 2, VIN), first);
        assertBoundedAscii(first);
    }

    @Test
    public void revocationHoldReusesTheOffersId() {
        WaveAdmission w = new WaveAdmission(MAX_CID, 2, 100.0, 10, 10, new CountingMetrics());
        w.open(NOW);
        w.offer(VIN, NOW + 5);
        String offered = w.offerIdFor(VIN);
        List<Revocation> revoked = w.halt(NOW, NOW + 10, NOW + 20);
        assertEquals(1, revoked.size());
        assertEquals(offered, w.offerIdFor(revoked.get(0).vin));
    }

    @Test
    public void checkinCandidateAndCheckinHoldReuseTheOffersId() {
        Map<Integer, Signal> s = new HashMap<>();
        for (int id : OtaSyncProcessor.INSTALL_RULE_SIGNAL_IDS) {
            s.put(id, new Signal(1.0, NOW - 5_000));
        }
        CarState car = new CarState(Collections.singletonMap("zcu-front", "1.0.0"), new HashSet<>(), s,
                "Europe/Berlin");
        Campaign c = new Campaign(MAX_CID, Collections.singletonMap("zcu-front", "1.0.0"),
                Collections.singletonMap(VIN, 2), false, OtaSyncProcessor.DEFAULT_SIGNAL_FRESHNESS_MS, true);
        VinStage stage = new VinStage(new CountingMetrics());
        Outcome candidate = stage.onCheckin(VIN, NOW, NOW, car, Collections.singletonList(c)).get(0);
        assertEquals(Kind.CANDIDATE, candidate.kind);

        Campaign halted = stage.onWaveHalted(c, 2, NOW + 1);
        Outcome hold = stage.onCheckin(VIN, NOW + 2, NOW + 2, car, Collections.singletonList(halted)).get(0);
        assertEquals(Kind.HOLD, hold.kind);

        String expected = OtaOfferIds.of(MAX_CID, 2, VIN);
        assertEquals(expected, candidate.offerId());
        assertEquals("checkin HOLD must reuse the offer's id", expected, hold.offerId());
        assertBoundedAscii(hold.offerId());
    }

    @Test
    public void statusAppHoldReusesTheOffersId() {
        OtaStatusProcessor.Hold h = new OtaStatusProcessor.Hold(VIN, MAX_CID, 2, NOW);
        assertEquals(OtaOfferIds.of(MAX_CID, 2, VIN), h.offerId());
        assertEquals(h.offerId(), new OtaStatusProcessor.Hold(VIN, MAX_CID, 2, NOW + 99_000).offerId());
        assertNotEquals(h.offerId(), new OtaStatusProcessor.Hold(VIN, MAX_CID, 3, NOW).offerId());
        assertBoundedAscii(h.offerId());
    }
}
