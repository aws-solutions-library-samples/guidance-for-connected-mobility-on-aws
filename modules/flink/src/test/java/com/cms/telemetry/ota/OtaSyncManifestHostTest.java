// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;

import java.nio.file.Files;
import java.nio.file.Paths;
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
 * The sync app takes the artifact host only from the campaign row's {@code manifestUrlHost} (T5.4h): a row without one
 * has no content, so the wave stage admits and offers nothing ({@code RefusedWaveClosed}); a row with one is offered
 * that host verbatim. There is no job-level fallback host.
 */
public class OtaSyncManifestHostTest {

    private static final String CID = "camp-host";
    private static final int WAVE = 1;
    private static final String VIN = "MRDN0000000000001";
    private static final List<String> WAVE_VINS = Arrays.asList(VIN, "MRDN0000000000002");
    private static final String SHA_HEX = "5a".repeat(32);
    private static final long ISSUED = 1_765_000_000_000L;

    private static Map<String, AttributeValue> item(String host) {
        Map<String, AttributeValue> m = new HashMap<>();
        m.put("campaignId", s(CID));
        m.put("status", s("RUNNING"));
        m.put("bundleId", s("bundle-1"));
        m.put("bundleVersion", s("2.0.0"));
        m.put("manifestKey", s("bundles/bundle-1/manifest.json"));
        m.put("manifestSha256", s(SHA_HEX));
        if (host != null) {
            m.put("manifestUrlHost", s(host));
        }
        return m;
    }

    private static AttributeValue s(String v) {
        return AttributeValue.builder().s(v).build();
    }

    private static CampaignRow row(String host) {
        return OtaSyncRecords.campaignFromItem(item(host), Collections.singletonMap(WAVE, WAVE_VINS), 600_000L);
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

    @Test
    public void aRowWithoutManifestUrlHostHasNoContentSoNothingIsOffered() {
        for (String host : new String[] {null, ""}) {
            CampaignRow r = row(host);
            assertEquals(CID, r.campaignId);
            assertNull("no host must fail closed, host=" + host, r.content);
        }
    }

    @Test
    public void aRowWithManifestUrlHostIsOfferedThatHostVerbatim() throws Exception {
        String host = "release-artifacts-7.s3.eu-central-1.amazonaws.com";
        CampaignRow r = row(host);
        assertNotNull(r.content);
        assertEquals(host, r.content.manifestUrlHost);
        OtaOffer o = OtaOffer.parseFrom(
                OtaOfferBuilder.offer(r.content, WAVE, VIN, WAVE_VINS, signedAuth(), ISSUED + 60_000L, false));
        assertEquals(host, o.getManifestUrlHost());
    }

    @Test
    public void theSyncJobReadsNoFallbackHostParameter() throws Exception {
        String src = new String(Files.readAllBytes(
                Paths.get("src/main/java/com/cms/telemetry/ota/OtaSyncProcessor.java")), "UTF-8");
        assertFalse(src.contains("\"ota.manifest.url.host\""));
    }
}
