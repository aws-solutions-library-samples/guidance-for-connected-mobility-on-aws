// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.Serializable;
import java.util.Arrays;
import java.util.Base64;
import java.util.Collection;

import com.google.protobuf.ByteString;
import com.google.protobuf.CodedOutputStream;
import com.google.protobuf.InvalidProtocolBufferException;
import com.google.protobuf.WireFormat;
import com.meridian.ota.v1.InstallRules;
import com.meridian.ota.v1.MerkleProof;
import com.meridian.ota.v1.OfferAction;
import com.meridian.ota.v1.OtaOffer;
import com.meridian.ota.v1.SignedWaveAuthorization;
import com.meridian.ota.v1.WaveAuthorization;

/**
 * Builds {@code meridian.ota.v1.OtaOffer} bytes for the OTA sync app (SDV OTA v1a "MQTT topics", D30, D31).
 *
 * <ul>
 *   <li>{@link #offer}: {@code OFFER} (or {@code RESUME}) for an admitted car, carrying the wave's stored
 *   {@code SignedWaveAuthorization} byte-for-byte and the car's VIN proof in the wave's Merkle root.</li>
 *   <li>{@link #hold}: {@code HOLD} (checkin or revocation) whose {@code issuedAtMs} is the halt's
 *   {@code holdIssuedAtMs}, never the checkin time (D30); no authorization or proof.</li>
 *   <li>{@link #cancel}: {@code CANCEL} whose {@code issuedAtMs} is the {@code CampaignCancelled} record's.</li>
 * </ul>
 *
 * Every action takes its {@code offerId} from {@link OtaOfferIds#of}, so a {@code HOLD} names the id its {@code OFFER}
 * carried (D31). Refusals raise {@link IllegalArgumentException} before any bytes are produced.
 */
public final class OtaOfferBuilder {

    private static final int SHA256_LEN = 32;
    private static final int AUTHORIZATION_FIELD = OtaOffer.AUTHORIZATION_FIELD_NUMBER;

    private OtaOfferBuilder() {
    }

    /** The bundle and manifest fields of a campaign row, copied into every {@code OFFER}/{@code RESUME}. */
    public static final class CampaignContent implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String campaignId;
        public final String bundleId;
        public final String bundleVersion;
        public final String manifestUrlHost;
        public final String manifestKey;
        private final byte[] manifestSha256;
        /** Null means "no rules message": the car applies its configured defaults. */
        public final InstallRules rules;

        public CampaignContent(String campaignId, String bundleId, String bundleVersion, String manifestUrlHost,
                String manifestKey, byte[] manifestSha256, InstallRules rules) {
            this.campaignId = requireNonEmpty("campaignId", campaignId);
            this.bundleId = requireNonEmpty("bundleId", bundleId);
            this.bundleVersion = requireNonEmpty("bundleVersion", bundleVersion);
            this.manifestUrlHost = requireNonEmpty("manifestUrlHost", manifestUrlHost);
            this.manifestKey = requireNonEmpty("manifestKey", manifestKey);
            if (manifestSha256 == null || manifestSha256.length != SHA256_LEN) {
                throw new IllegalArgumentException("manifestSha256 must be 32 bytes");
            }
            this.manifestSha256 = manifestSha256.clone();
            this.rules = rules;
        }

        public byte[] manifestSha256() {
            return manifestSha256.clone();
        }
    }

    /**
     * Builds an {@code OFFER} ({@code resumed == false}) or {@code RESUME} for {@code vin}.
     *
     * @param signedAuthorizationB64 the {@code WaveOpened} record's base64 {@code signedAuthorization}: a serialized
     *     {@code SignedWaveAuthorization}, placed in the offer exactly as decoded
     * @param waveVins the wave's VIN set (the set the authorization's {@code vin_merkle_root} covers)
     * @param issuedAtMs envelope {@code issued_at_ms}, cloud epoch ms
     * @throws IllegalArgumentException if the authorization does not decode, names another campaign, wave or
     *     manifest, has no signature, or its {@code vin_merkle_root} is not the root of the proof for {@code vin}; or
     *     {@code vin} is not in {@code waveVins}
     */
    public static byte[] offer(CampaignContent campaign, int wave, String vin, Collection<String> waveVins,
            String signedAuthorizationB64, long issuedAtMs, boolean resumed) {
        return offer(campaign, wave, vin, new OtaMerkle.Tree(waveVins), signedAuthorizationB64, issuedAtMs, resumed);
    }

    /**
     * As {@link #offer(CampaignContent, int, String, Collection, String, long, boolean)} over a prebuilt tree of the
     * wave's VIN set, so a caller offering many cars of one wave hashes the set once.
     */
    public static byte[] offer(CampaignContent campaign, int wave, String vin, OtaMerkle.Tree waveTree,
            String signedAuthorizationB64, long issuedAtMs, boolean resumed) {
        if (waveTree == null) {
            throw new IllegalArgumentException("wave tree is null");
        }
        if (campaign == null) {
            throw new IllegalArgumentException("campaign is null");
        }
        byte[] signedBytes = decodeBase64(signedAuthorizationB64);
        WaveAuthorization auth = readAuthorization(signedBytes);
        if (!campaign.campaignId.equals(auth.getCampaignId()) || auth.getWave() != wave) {
            throw new IllegalArgumentException("authorization is for another campaign or wave");
        }
        if (!Arrays.equals(campaign.manifestSha256, auth.getManifestSha256().toByteArray())) {
            throw new IllegalArgumentException("authorization is for another manifest");
        }
        byte[] root = auth.getVinMerkleRoot().toByteArray();
        if (root.length != SHA256_LEN) {
            throw new IllegalArgumentException("authorization vin_merkle_root is not 32 bytes");
        }
        MerkleProof proof = waveTree.proof(vin);
        if (!OtaMerkle.verify(vin, proof, root)) {
            throw new IllegalArgumentException("proof root differs from the authorization's vin_merkle_root");
        }

        OtaOffer.Builder b = envelope(campaign.campaignId, wave, vin, issuedAtMs,
                resumed ? OfferAction.OFFER_ACTION_RESUME : OfferAction.OFFER_ACTION_OFFER)
                .setBundleId(campaign.bundleId)
                .setBundleVersion(campaign.bundleVersion)
                .setManifestUrlHost(campaign.manifestUrlHost)
                .setManifestKey(campaign.manifestKey)
                .setManifestSha256(ByteString.copyFrom(campaign.manifestSha256))
                .setProof(proof);
        if (campaign.rules != null) {
            b.setRules(campaign.rules);
        }
        return appendAuthorization(b.build().toByteArray(), signedBytes);
    }

    /** Builds a {@code HOLD} for {@code vin}; {@code issued_at_ms} is the halt's {@code holdIssuedAtMs} (D30). */
    public static byte[] hold(String campaignId, int wave, String vin, long holdIssuedAtMs) {
        return envelope(campaignId, wave, vin, holdIssuedAtMs, OfferAction.OFFER_ACTION_HOLD).build().toByteArray();
    }

    /** Builds a {@code CANCEL} for {@code vin}; {@code issued_at_ms} is the {@code CampaignCancelled} record's. */
    public static byte[] cancel(String campaignId, int wave, String vin, long cancelIssuedAtMs) {
        return envelope(campaignId, wave, vin, cancelIssuedAtMs, OfferAction.OFFER_ACTION_CANCEL).build()
                .toByteArray();
    }

    private static OtaOffer.Builder envelope(String campaignId, int wave, String vin, long issuedAtMs,
            OfferAction action) {
        if (issuedAtMs <= 0) {
            throw new IllegalArgumentException("issuedAtMs must be positive");
        }
        return OtaOffer.newBuilder()
                .setOfferId(OtaOfferIds.of(campaignId, wave, vin))
                .setCampaignId(campaignId)
                .setWave(wave)
                .setIssuedAtMs(issuedAtMs)
                .setAction(action);
    }

    /**
     * Appends field 13 ({@code authorization}) with {@code signedBytes} as its exact payload. Protobuf parsers accept
     * fields in any order, so the result decodes as one {@code OtaOffer} while the authorization is never
     * re-serialized from a parsed message.
     */
    private static byte[] appendAuthorization(byte[] offerWithoutAuth, byte[] signedBytes) {
        try {
            ByteArrayOutputStream out = new ByteArrayOutputStream(offerWithoutAuth.length + signedBytes.length + 8);
            out.write(offerWithoutAuth);
            CodedOutputStream cos = CodedOutputStream.newInstance(out);
            cos.writeTag(AUTHORIZATION_FIELD, WireFormat.WIRETYPE_LENGTH_DELIMITED);
            cos.writeUInt32NoTag(signedBytes.length);
            cos.writeRawBytes(signedBytes);
            cos.flush();
            return out.toByteArray();
        } catch (IOException e) {
            throw new IllegalStateException("in-memory write failed", e);
        }
    }

    /** Parses the signed envelope and its authorization only to read fields; the bytes are never re-encoded. */
    private static WaveAuthorization readAuthorization(byte[] signedBytes) {
        try {
            SignedWaveAuthorization signed = SignedWaveAuthorization.parseFrom(signedBytes);
            if (signed.getAuthorizationBytes().isEmpty() || signed.getSignatureDer().isEmpty()) {
                throw new IllegalArgumentException("signed authorization lacks bytes or signature");
            }
            return WaveAuthorization.parseFrom(signed.getAuthorizationBytes());
        } catch (InvalidProtocolBufferException e) {
            throw new IllegalArgumentException("signed authorization does not decode", e);
        }
    }

    private static byte[] decodeBase64(String b64) {
        if (b64 == null || b64.isEmpty()) {
            throw new IllegalArgumentException("signedAuthorization is empty");
        }
        try {
            return Base64.getDecoder().decode(b64);
        } catch (IllegalArgumentException e) {
            throw new IllegalArgumentException("signedAuthorization is not base64", e);
        }
    }

    private static String requireNonEmpty(String name, String value) {
        if (value == null || value.isEmpty()) {
            throw new IllegalArgumentException(name + " is empty");
        }
        return value;
    }
}
