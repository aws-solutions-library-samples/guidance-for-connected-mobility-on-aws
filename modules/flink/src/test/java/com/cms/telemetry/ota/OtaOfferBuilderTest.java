// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertArrayEquals;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Base64;
import java.util.List;

import org.junit.Test;

import com.cms.telemetry.ota.OtaOfferBuilder.CampaignContent;
import com.google.protobuf.ByteString;
import com.google.protobuf.CodedInputStream;
import com.google.protobuf.WireFormat;
import com.meridian.ota.v1.Channel;
import com.meridian.ota.v1.InstallRules;
import com.meridian.ota.v1.OfferAction;
import com.meridian.ota.v1.OtaOffer;
import com.meridian.ota.v1.SignedWaveAuthorization;
import com.meridian.ota.v1.WaveAuthorization;

/** T5.4c: {@code OtaOffer} bytes for OFFER, RESUME, HOLD and CANCEL (spec "MQTT topics", D30, D31). */
public class OtaOfferBuilderTest {

    private static final String CID = "camp-0001";
    private static final int WAVE = 2;
    private static final String VIN = "MRDN0000000000003";
    private static final List<String> WAVE_VINS = Arrays.asList(
            "MRDN0000000000001", "MRDN0000000000002", VIN, "MRDN0000000000004", "MRDN0000000000005");
    private static final long AUTH_ISSUED = 1_765_000_000_000L;
    private static final long NOW = AUTH_ISSUED + 60_000L;
    private static final long HOLD_ISSUED = AUTH_ISSUED + 30_000L;
    private static final byte[] MANIFEST_SHA = filled(32, (byte) 0x5a);
    private static final InstallRules RULES = InstallRules.newBuilder()
            .setRequireParked(true).setMinSocPct(40).setWindowStartMinute(60).setWindowEndMinute(300).build();

    private static CampaignContent campaign() {
        return new CampaignContent(CID, "bundle-1", "2.0.0", "ota-artifacts.s3.us-west-2.amazonaws.com",
                "bundles/bundle-1/manifest.json", MANIFEST_SHA, RULES);
    }

    private static byte[] signedAuth(List<String> vins) {
        byte[] authBytes = WaveAuthorization.newBuilder()
                .setCampaignId(CID).setWave(WAVE)
                .setManifestSha256(ByteString.copyFrom(MANIFEST_SHA))
                .setModel("meridian-sedan").setChannel(Channel.CHANNEL_PROD)
                .setVinMerkleRoot(ByteString.copyFrom(OtaMerkle.root(vins)))
                .setNotBeforeMs(AUTH_ISSUED).setNotAfterMs(AUTH_ISSUED + 86_400_000L)
                .setApprovalId("appr-1").setIssuedAtMs(AUTH_ISSUED)
                .build().toByteArray();
        return SignedWaveAuthorization.newBuilder()
                .setAuthorizationBytes(ByteString.copyFrom(authBytes))
                .setSignatureDer(ByteString.copyFrom(filled(71, (byte) 0x30)))
                .build().toByteArray();
    }

    private static String b64(byte[] b) {
        return Base64.getEncoder().encodeToString(b);
    }

    /** Builds an offer, turning any refusal into an assertion failure. */
    private static byte[] buildOffer(byte[] signed, boolean resumed) {
        try {
            return OtaOfferBuilder.offer(campaign(), WAVE, VIN, WAVE_VINS, b64(signed), NOW, resumed);
        } catch (IllegalArgumentException e) {
            fail("valid offer refused: " + e.getMessage());
            return null;
        }
    }

    /** Raw bytes of OtaOffer field 13 as they appear on the wire (no re-serialization). */
    private static byte[] rawAuthorizationField(byte[] offer) throws Exception {
        CodedInputStream in = CodedInputStream.newInstance(offer);
        byte[] found = null;
        int tag;
        while ((tag = in.readTag()) != 0) {
            if (WireFormat.getTagFieldNumber(tag) == OtaOffer.AUTHORIZATION_FIELD_NUMBER) {
                assertEquals("authorization appears once", null, found);
                found = in.readBytes().toByteArray();
            } else {
                in.skipField(tag);
            }
        }
        return found;
    }

    @Test
    public void offerCarriesCampaignFieldsActionIdAndRules() throws Exception {
        OtaOffer o = OtaOffer.parseFrom(buildOffer(signedAuth(WAVE_VINS), false));
        assertEquals(OfferAction.OFFER_ACTION_OFFER, o.getAction());
        assertEquals(OtaOfferIds.of(CID, WAVE, VIN), o.getOfferId());
        assertEquals(CID, o.getCampaignId());
        assertEquals(WAVE, o.getWave());
        assertEquals("bundle-1", o.getBundleId());
        assertEquals("2.0.0", o.getBundleVersion());
        assertEquals("ota-artifacts.s3.us-west-2.amazonaws.com", o.getManifestUrlHost());
        assertEquals("bundles/bundle-1/manifest.json", o.getManifestKey());
        assertArrayEquals(MANIFEST_SHA, o.getManifestSha256().toByteArray());
        assertEquals(RULES, o.getRules());
        assertEquals(NOW, o.getIssuedAtMs());
        assertFalse(o.hasHoldUntilMs());
    }

    @Test
    public void resumedWaveBuildsResume() throws Exception {
        OtaOffer o = OtaOffer.parseFrom(buildOffer(signedAuth(WAVE_VINS), true));
        assertEquals(OfferAction.OFFER_ACTION_RESUME, o.getAction());
        assertEquals(OtaOfferIds.of(CID, WAVE, VIN), o.getOfferId());
        assertTrue(o.hasAuthorization());
        assertTrue(o.hasProof());
    }

    @Test
    public void authorizationBytesAreTheInputBytesExactly() throws Exception {
        byte[] signed = signedAuth(WAVE_VINS);
        byte[] offer = buildOffer(signed, false);
        assertArrayEquals(signed, rawAuthorizationField(offer));
        OtaOffer o = OtaOffer.parseFrom(offer);
        SignedWaveAuthorization in = SignedWaveAuthorization.parseFrom(signed);
        assertEquals(in.getAuthorizationBytes(), o.getAuthorization().getAuthorizationBytes());
        assertEquals(in.getSignatureDer(), o.getAuthorization().getSignatureDer());
    }

    @Test
    public void proofVerifiesAgainstTheAuthorizationRoot() throws Exception {
        OtaOffer o = OtaOffer.parseFrom(buildOffer(signedAuth(WAVE_VINS), false));
        byte[] root = WaveAuthorization.parseFrom(o.getAuthorization().getAuthorizationBytes())
                .getVinMerkleRoot().toByteArray();
        assertTrue("proof verifies for the car's VIN", OtaMerkle.verify(VIN, o.getProof(), root));
        assertFalse("proof is not another VIN's", OtaMerkle.verify("MRDN0000000000001", o.getProof(), root));
    }

    @Test
    public void rootMismatchIsRefused() {
        List<String> otherSet = new ArrayList<>(WAVE_VINS);
        otherSet.add("MRDN0000000000009");
        try {
            OtaOfferBuilder.offer(campaign(), WAVE, VIN, WAVE_VINS, b64(signedAuth(otherSet)), NOW, false);
            fail("offer with a root over another VIN set was built");
        } catch (IllegalArgumentException expected) {
            assertTrue(expected.getMessage().contains("vin_merkle_root"));
        }
    }

    @Test
    public void vinOutsideTheWaveIsRefused() {
        try {
            OtaOfferBuilder.offer(campaign(), WAVE, "MRDN0000000000009", WAVE_VINS, b64(signedAuth(WAVE_VINS)),
                    NOW, false);
            fail("offer for a VIN outside the wave was built");
        } catch (IllegalArgumentException expected) {
            // refused
        }
    }

    @Test
    public void undecodableOrUnsignedAuthorizationIsRefused() throws Exception {
        byte[] unsigned = SignedWaveAuthorization.newBuilder()
                .setAuthorizationBytes(SignedWaveAuthorization.parseFrom(signedAuth(WAVE_VINS))
                        .getAuthorizationBytes())
                .build().toByteArray();
        for (String bad : new String[] {null, "", "!!not base64!!", b64(new byte[] {(byte) 0xff, 0x01}),
                b64(unsigned)}) {
            try {
                OtaOfferBuilder.offer(campaign(), WAVE, VIN, WAVE_VINS, bad, NOW, false);
                fail("authorization accepted: " + bad);
            } catch (IllegalArgumentException expected) {
                // refused
            }
        }
    }

    @Test
    public void holdSharesTheOfferIdAndCarriesTheHaltTime() throws Exception {
        OtaOffer offer = OtaOffer.parseFrom(buildOffer(signedAuth(WAVE_VINS), false));
        OtaOffer hold = OtaOffer.parseFrom(OtaOfferBuilder.hold(CID, WAVE, VIN, HOLD_ISSUED));
        assertEquals(OfferAction.OFFER_ACTION_HOLD, hold.getAction());
        assertEquals(offer.getOfferId(), hold.getOfferId());
        assertEquals("HOLD carries the halt's holdIssuedAtMs, not the checkin time", HOLD_ISSUED,
                hold.getIssuedAtMs());
        assertEquals(CID, hold.getCampaignId());
        assertEquals(WAVE, hold.getWave());
        assertFalse(hold.hasAuthorization());
        assertFalse(hold.hasProof());
    }

    @Test
    public void cancelSharesTheOfferIdAndCarriesTheRecordTime() throws Exception {
        long cancelAt = AUTH_ISSUED + 90_000L;
        OtaOffer c = OtaOffer.parseFrom(OtaOfferBuilder.cancel(CID, WAVE, VIN, cancelAt));
        assertEquals(OfferAction.OFFER_ACTION_CANCEL, c.getAction());
        assertEquals(OtaOfferIds.of(CID, WAVE, VIN), c.getOfferId());
        assertEquals(cancelAt, c.getIssuedAtMs());
        assertFalse(c.hasAuthorization());
        assertFalse(c.hasProof());
    }

    @Test
    public void authorizationForAnotherCampaignOrManifestIsRefused() {
        CampaignContent otherManifest = new CampaignContent(CID, "bundle-1", "2.0.0",
                "ota-artifacts.s3.us-west-2.amazonaws.com", "k", filled(32, (byte) 1), null);
        CampaignContent otherCampaign = new CampaignContent("camp-0002", "bundle-1", "2.0.0",
                "ota-artifacts.s3.us-west-2.amazonaws.com", "k", MANIFEST_SHA, null);
        for (CampaignContent c : new CampaignContent[] {otherManifest, otherCampaign}) {
            try {
                OtaOfferBuilder.offer(c, WAVE, VIN, WAVE_VINS, b64(signedAuth(WAVE_VINS)), NOW, false);
                fail("mismatched authorization accepted");
            } catch (IllegalArgumentException expected) {
                // refused
            }
        }
        try {
            OtaOfferBuilder.offer(campaign(), WAVE + 1, VIN, WAVE_VINS, b64(signedAuth(WAVE_VINS)), NOW, false);
            fail("authorization for another wave accepted");
        } catch (IllegalArgumentException expected) {
            // refused
        }
    }

    @Test
    public void absentRulesLeaveRulesUnset() throws Exception {
        CampaignContent noRules = new CampaignContent(CID, "bundle-1", "2.0.0",
                "ota-artifacts.s3.us-west-2.amazonaws.com", "k", MANIFEST_SHA, null);
        OtaOffer o = OtaOffer.parseFrom(
                OtaOfferBuilder.offer(noRules, WAVE, VIN, WAVE_VINS, b64(signedAuth(WAVE_VINS)), NOW, false));
        assertFalse(o.hasRules());
        assertNotNull(o.getAuthorization());
    }

    private static byte[] filled(int n, byte v) {
        byte[] b = new byte[n];
        Arrays.fill(b, v);
        return b;
    }
}
