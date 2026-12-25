// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;

/**
 * The one builder of {@code OtaOffer.offerId} for both OTA Flink apps (SDV OTA v1a D31 "Cap and ID rules, corrected",
 * cloud obligation). Every offer, re-offer, revocation {@code HOLD} and checkin {@code HOLD} for a car takes its id from
 * here, so a {@code HOLD} always names the id its {@code OFFER} carried.
 *
 * <p>Contract: the result is ASCII, 1..{@link #MAX_BYTES} bytes, a pure function of {@code (campaignId, wave, vin)}
 * (same inputs give the same id, across processes and restarts), and distinct inputs give distinct ids. The car refuses
 * (writes nothing for) an {@code OFFER}/{@code RESUME} whose {@code offerId} is over 64 bytes, so an over-long id here
 * would make the campaign undeliverable. A {@code HOLD}/{@code CANCEL} with an over-long {@code offerId} but a valid
 * {@code campaignId} still records the campaign watermark (D31), so halts stay effective either way; determinism matters
 * because re-sent {@code HOLD}s and re-offers must name the id the car acted on.
 */
public final class OtaOfferIds {

    /** Car-side limit for {@code campaignId} and {@code offerId}. */
    public static final int MAX_BYTES = 64;

    private OtaOfferIds() {
    }

    /**
     * Builds the {@code offerId} for {@code vin} in {@code (campaignId, wave)}.
     *
     * @throws IllegalArgumentException if {@code campaignId} is empty, non-ASCII or over {@link #MAX_BYTES} bytes, or
     *                                  {@code vin} is empty or non-ASCII
     */
    public static String of(String campaignId, int wave, String vin) {
        byte[] cid = requireAscii("campaignId", campaignId);
        if (cid.length > MAX_BYTES) {
            throw new IllegalArgumentException("campaignId over " + MAX_BYTES + " bytes");
        }
        byte[] v = requireAscii("vin", vin);
        // Length-prefixed encoding, so no two distinct (campaignId, wave, vin) triples share an encoding.
        ByteBuffer enc = ByteBuffer.allocate(4 + cid.length + 4 + 4 + v.length);
        enc.putInt(cid.length).put(cid).putInt(wave).putInt(v.length).put(v);
        byte[] digest;
        try {
            digest = MessageDigest.getInstance("SHA-256").digest(enc.array());
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException("SHA-256 unavailable", e);
        }
        // 32 bytes as lowercase hex: exactly 64 ASCII bytes.
        StringBuilder out = new StringBuilder(digest.length * 2);
        for (byte b : digest) {
            out.append(HEX[(b >> 4) & 0xf]).append(HEX[b & 0xf]);
        }
        return out.toString();
    }

    private static final char[] HEX = "0123456789abcdef".toCharArray();

    private static byte[] requireAscii(String name, String value) {
        if (value == null || value.isEmpty()) {
            throw new IllegalArgumentException(name + " is empty");
        }
        for (int i = 0; i < value.length(); i++) {
            char c = value.charAt(i);
            if (c < 0x20 || c > 0x7e) {
                throw new IllegalArgumentException(name + " is not printable ASCII");
            }
        }
        return value.getBytes(StandardCharsets.US_ASCII);
    }
}
