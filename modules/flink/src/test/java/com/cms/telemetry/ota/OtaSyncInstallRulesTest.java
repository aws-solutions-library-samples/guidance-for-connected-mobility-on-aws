// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.util.Arrays;
import java.util.Base64;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import org.junit.Test;

import com.cms.telemetry.ota.OtaSyncRecords.CampaignRow;
import com.google.protobuf.ByteString;
import com.meridian.ota.v1.Channel;
import com.meridian.ota.v1.OtaOffer;
import com.meridian.ota.v1.SignedWaveAuthorization;
import com.meridian.ota.v1.WaveAuthorization;

import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

/**
 * Security cycle 1 flink-sync W2: the campaign row's two-person-approved {@code rules} reach the car in every
 * {@code OFFER}/{@code RESUME} as {@code InstallRules}. A row whose {@code rules} has an unknown key, a wrong type
 * or an out-of-range value has no content, so it admits and offers nothing.
 */
public class OtaSyncInstallRulesTest {

    private static final String CID = "camp-rules";
    private static final int WAVE = 1;
    private static final String VIN = "MRDN0000000000001";
    private static final List<String> WAVE_VINS = Arrays.asList(VIN, "MRDN0000000000002");
    private static final String SHA_HEX = "5a".repeat(32);
    private static final long ISSUED = 1_765_000_000_000L;

    private static AttributeValue s(String v) {
        return AttributeValue.builder().s(v).build();
    }

    private static AttributeValue n(long v) {
        return AttributeValue.builder().n(Long.toString(v)).build();
    }

    private static AttributeValue b(boolean v) {
        return AttributeValue.builder().bool(v).build();
    }

    private static AttributeValue m(Map<String, AttributeValue> v) {
        return AttributeValue.builder().m(v).build();
    }

    private static Map<String, AttributeValue> rules(Object... kv) {
        Map<String, AttributeValue> out = new HashMap<>();
        for (int i = 0; i < kv.length; i += 2) {
            out.put((String) kv[i], (AttributeValue) kv[i + 1]);
        }
        return out;
    }

    private static CampaignRow row(Map<String, AttributeValue> rules) {
        Map<String, AttributeValue> item = new HashMap<>();
        item.put("campaignId", s(CID));
        item.put("status", s("RUNNING"));
        item.put("bundleId", s("bundle-1"));
        item.put("bundleVersion", s("2.0.0"));
        item.put("manifestKey", s("bundles/bundle-1/manifest.json"));
        item.put("manifestSha256", s(SHA_HEX));
        item.put("manifestUrlHost", s("artifacts.s3.us-west-2.amazonaws.com"));
        if (rules != null) {
            item.put("rules", m(rules));
        }
        return OtaSyncRecords.campaignFromItem(item, Collections.singletonMap(WAVE, WAVE_VINS), 600_000L);
    }

    private static String signedAuth() {
        byte[] sha = new byte[32];
        Arrays.fill(sha, (byte) 0x5a);
        byte[] auth = WaveAuthorization.newBuilder()
                .setCampaignId(CID).setWave(WAVE).setManifestSha256(ByteString.copyFrom(sha))
                .setModel("meridian-sedan").setChannel(Channel.CHANNEL_PROD)
                .setVinMerkleRoot(ByteString.copyFrom(OtaMerkle.root(WAVE_VINS)))
                .setNotBeforeMs(ISSUED).setNotAfterMs(ISSUED + 86_400_000L)
                .setApprovalId("appr-1").setIssuedAtMs(ISSUED)
                .build().toByteArray();
        byte[] der = new byte[71];
        Arrays.fill(der, (byte) 0x30);
        return Base64.getEncoder().encodeToString(SignedWaveAuthorization.newBuilder()
                .setAuthorizationBytes(ByteString.copyFrom(auth)).setSignatureDer(ByteString.copyFrom(der))
                .build().toByteArray());
    }

    private static OtaOffer offer(CampaignRow r, boolean resumed) throws Exception {
        assertNotNull("a valid row must have content", r.content);
        return OtaOffer.parseFrom(
                OtaOfferBuilder.offer(r.content, WAVE, VIN, WAVE_VINS, signedAuth(), ISSUED + 60_000L, resumed));
    }

    @Test
    public void minSocPctReachesTheOfferAndTheResume() throws Exception {
        CampaignRow r = row(rules("minSocPct", n(80)));
        for (boolean resumed : new boolean[] {false, true}) {
            OtaOffer o = offer(r, resumed);
            assertTrue("offer must carry rules, resumed=" + resumed, o.hasRules());
            assertTrue(o.getRules().hasMinSocPct());
            assertEquals(80, o.getRules().getMinSocPct());
            assertFalse("absent keys stay unset (car default)", o.getRules().hasMaxSpeedKph());
            assertFalse(o.getRules().hasWindowStartMinute());
        }
    }

    @Test
    public void installWindowMapsStartAndEnd() throws Exception {
        CampaignRow r = row(rules("installWindow", m(rules("startMinute", n(120), "endMinute", n(240)))));
        OtaOffer o = offer(r, false);
        assertEquals(120, o.getRules().getWindowStartMinute());
        assertEquals(240, o.getRules().getWindowEndMinute());
        assertTrue(r.hasInstallWindow);
    }

    @Test
    public void everyKeyMapsAndFreshnessStaysInTheCloud() throws Exception {
        CampaignRow r = row(rules("requireParked", b(true), "maxSpeedKph", n(5), "requireIgnitionOff", b(false),
                "minSocPct", n(60), "signalFreshnessMs", n(120_000),
                "installWindow", m(rules("startMinute", n(1380), "endMinute", n(120)))));
        OtaOffer o = offer(r, false);
        assertTrue(o.getRules().getRequireParked());
        assertEquals(5, o.getRules().getMaxSpeedKph());
        assertTrue(o.getRules().hasRequireIgnitionOff());
        assertFalse(o.getRules().getRequireIgnitionOff());
        assertEquals(60, o.getRules().getMinSocPct());
        assertEquals(1380, o.getRules().getWindowStartMinute());
        assertEquals(120, o.getRules().getWindowEndMinute());
        assertEquals(120_000L, r.signalFreshnessMs);
    }

    @Test
    public void absentOrEmptyRulesSetNoRulesFields() throws Exception {
        for (Map<String, AttributeValue> rules : Arrays.asList(null, new HashMap<String, AttributeValue>())) {
            OtaOffer o = offer(row(rules), false);
            assertFalse("no rules message: the car applies its defaults, rules=" + rules, o.hasRules());
        }
    }

    @Test
    public void unknownKeyRefusesTheRow() {
        assertNull(row(rules("minSocPct", n(80), "parked", b(true))).content);
    }

    @Test
    public void outOfRangeOrWrongTypeRefusesTheRow() {
        List<Map<String, AttributeValue>> bad = Arrays.asList(
                rules("minSocPct", n(101)),
                rules("minSocPct", n(-1)),
                rules("minSocPct", b(true)),
                rules("minSocPct", AttributeValue.builder().n("80.5").build()),
                rules("maxSpeedKph", n(251)),
                rules("requireParked", n(1)),
                rules("signalFreshnessMs", n(999)),
                rules("installWindow", m(rules("startMinute", n(120), "endMinute", n(120)))),
                rules("installWindow", m(rules("startMinute", n(120), "endMinute", n(1440)))),
                rules("installWindow", m(rules("startMinute", n(120)))),
                rules("installWindow", m(rules("startMinute", n(1), "endMinute", n(2), "tz", s("UTC")))));
        for (Map<String, AttributeValue> rules : bad) {
            assertNull("must refuse rules=" + rules, row(rules).content);
        }
    }

    @Test
    public void aNonMapRulesRefusesTheRow() {
        Map<String, AttributeValue> item = new HashMap<>();
        item.put("campaignId", s(CID));
        item.put("bundleId", s("bundle-1"));
        item.put("bundleVersion", s("2.0.0"));
        item.put("manifestKey", s("k"));
        item.put("manifestSha256", s(SHA_HEX));
        item.put("manifestUrlHost", s("artifacts.s3.us-west-2.amazonaws.com"));
        item.put("rules", s("minSocPct=80"));
        assertNull(OtaSyncRecords.campaignFromItem(item, Collections.singletonMap(WAVE, WAVE_VINS), 600_000L)
                .content);
    }
}
