// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
/*
 * Template sync-ID helpers for FWE Last Known State state templates.
 *
 * Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D2.
 *
 * SYNC ID FORMAT: lks:{name}@{h12}
 *   h12 = first 12 lowercase hex chars of SHA-256 over the deterministically
 *   serialized StateTemplateInformation bytes, with state_template_sync_id
 *   cleared, signal IDs sorted and de-duplicated.
 *
 * Uses com.cms.telemetry.proto.StateTemplatesProto.StateTemplateInformation, serialized with
 * CodedOutputStream.useDeterministicSerialization(). Repeated fields keep insertion order (sorted
 * here, as in the Python encoder); deterministic mode only fixes map ordering.
 */
package com.cms.telemetry;

import com.cms.telemetry.proto.StateTemplatesProto.StateTemplateInformation;
import com.cms.telemetry.proto.StateTemplatesProto.OnChangeUpdateStrategy;
import com.cms.telemetry.proto.StateTemplatesProto.PeriodicUpdateStrategy;
import com.google.protobuf.CodedOutputStream;

import java.io.ByteArrayOutputStream;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashSet;
import java.util.List;
import java.util.regex.Pattern;

/**
 * Sync-ID helpers for Last Known State state templates.
 *
 * <p>All public methods are pure functions with no side effects. This class
 * exists solely to be called from {@code StateTemplateSync} and to be tested
 * against the shared vector file at
 * {@code modules/flink/src/test/resources/state_template_sync_id_vectors.json}.
 */
public final class StateTemplateSyncIds {

    public static final String SYNC_ID_PREFIX = "lks:";
    /** FWE evaluates LKS once a second, so CMS refuses shorter periods (spec D4). */
    public static final long MIN_PERIOD_MS = 1_000L;
    public static final long MAX_PERIOD_MS = 86_400_000L;

    private static final Pattern NAME_RE =
            Pattern.compile("[A-Za-z0-9_:\\-]{1,100}");
    private static final Pattern HEX12_RE =
            Pattern.compile("[0-9a-f]{12}");

    private StateTemplateSyncIds() {}

    /**
     * Validate a template name.
     *
     * @return an error string, or {@code null} if valid.
     */
    public static String validateName(String name) {
        if (name == null) {
            return "name must not be null";
        }
        if (!NAME_RE.matcher(name).matches()) {
            return "name must match [A-Za-z0-9_:-]{1,100}; got: " + name;
        }
        return null;
    }

    /**
     * Normalize a list of signal IDs: sort and de-duplicate.
     *
     * @param ids raw signal ID list (may be unsorted, may contain duplicates)
     * @return sorted, de-duplicated list
     * @throws IllegalArgumentException on empty list or IDs outside 1..4294967295
     */
    public static List<Integer> normalizeSignalIds(List<Integer> ids) {
        if (ids == null || ids.isEmpty()) {
            throw new IllegalArgumentException("signal_ids must be non-empty");
        }
        // Use long comparison to handle the full uint32 range.
        // Java int is signed; 4294967295 wraps to -1 as int.
        List<Integer> deduped = new ArrayList<>(new HashSet<>(ids));
        for (int id : deduped) {
            long v = Integer.toUnsignedLong(id);
            if (v < 1 || v > 4_294_967_295L) {
                throw new IllegalArgumentException(
                        "signal ID must be 1..4294967295; got " + id);
            }
        }
        Collections.sort(deduped, Integer::compareUnsigned);
        return deduped;
    }

    /**
     * Encode a {@link StateTemplateInformation} to wire bytes deterministically.
     *
     * <p>The {@code state_template_sync_id} field is cleared before serialization so
     * the hash covers only the signal set and strategy.
     *
     * @param signalIds already sorted and de-duplicated signal IDs
     * @param periodMs  period in ms for a periodic strategy; {@code null} means on-change
     * @return proto wire bytes
     */
    public static byte[] encodeTemplateInfo(List<Integer> signalIds, Long periodMs) {
        StateTemplateInformation.Builder builder = StateTemplateInformation.newBuilder();

        // Field 1 (state_template_sync_id) cleared: do not set it.

        // Field 3 or 4: update strategy
        if (periodMs == null) {
            builder.setOnChangeUpdateStrategy(
                    OnChangeUpdateStrategy.getDefaultInstance());
        } else {
            builder.setPeriodicUpdateStrategy(
                    PeriodicUpdateStrategy.newBuilder()
                            .setPeriodMs(periodMs)
                            .build());
        }

        // Field 5: signal IDs (packed uint32)
        for (int id : signalIds) {
            builder.addSignalIds(id);
        }

        StateTemplateInformation msg = builder.build();

        // Deterministic mode only fixes map ordering (this message has none); repeated fields keep insertion order,
        // which is sorted here. Kept so a future map field can't change the hash between runs.
        try {
            int size = msg.getSerializedSize();
            ByteArrayOutputStream baos = new ByteArrayOutputStream(size);
            CodedOutputStream cos = CodedOutputStream.newInstance(baos);
            cos.useDeterministicSerialization();
            msg.writeTo(cos);
            cos.flush();
            return baos.toByteArray();
        } catch (Exception e) {
            throw new RuntimeException("Failed to serialize StateTemplateInformation", e);
        }
    }

    /**
     * Compute the sync ID for a state template.
     *
     * <p>Format: {@code lks:{name}@{h12}} where {@code h12} is the first 12
     * lowercase hex characters of the SHA-256 hash of
     * {@link #encodeTemplateInfo(List, Long)}.
     *
     * @param name      template name; an invalid one throws {@link IllegalArgumentException}
     * @param signalIds raw signal IDs (sorted and de-duplicated by this method)
     * @param periodMs  period for periodic strategy; {@code null} means on-change
     * @return sync ID string
     */
    public static String syncId(String name, List<Integer> signalIds, Long periodMs) {
        String nameError = validateName(name);
        if (nameError != null) {
            throw new IllegalArgumentException(nameError);
        }
        if (periodMs != null && (periodMs < MIN_PERIOD_MS || periodMs > MAX_PERIOD_MS)) {
            throw new IllegalArgumentException(
                    "periodMs must be in " + MIN_PERIOD_MS + ".." + MAX_PERIOD_MS + "; got " + periodMs);
        }
        List<Integer> normed = normalizeSignalIds(signalIds);
        byte[] infoBytes = encodeTemplateInfo(normed, periodMs);
        String h12 = sha256hex12(infoBytes);
        return SYNC_ID_PREFIX + name + "@" + h12;
    }

    /**
     * Parse a sync ID string.
     *
     * <p>Returns a two-element array {@code [name, hash12]}, or {@code null} if
     * {@code s} is not a valid sync ID. Strips the {@code "lks:"} prefix and
     * splits at the LAST {@code '@'}.
     *
     * @param s the string to parse
     * @return {@code [name, hash12]} or {@code null}
     */
    public static String[] parseSyncId(String s) {
        if (s == null || !s.startsWith(SYNC_ID_PREFIX)) {
            return null;
        }
        String afterPrefix = s.substring(SYNC_ID_PREFIX.length());
        int atPos = afterPrefix.lastIndexOf('@');
        if (atPos < 0) {
            return null;
        }
        String namePart = afterPrefix.substring(0, atPos);
        String hashPart = afterPrefix.substring(atPos + 1);
        if (!HEX12_RE.matcher(hashPart).matches()) {
            return null;
        }
        if (validateName(namePart) != null) {
            return null;
        }
        return new String[]{namePart, hashPart};
    }

    // ── Internal helpers ────────────────────────────────────────────────────

    private static String sha256hex12(byte[] data) {
        try {
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            byte[] digest = md.digest(data);
            StringBuilder sb = new StringBuilder(64);
            for (byte b : digest) {
                sb.append(String.format("%02x", b & 0xFF));
            }
            return sb.substring(0, 12);
        } catch (NoSuchAlgorithmException e) {
            throw new RuntimeException("SHA-256 not available", e);
        }
    }
}
