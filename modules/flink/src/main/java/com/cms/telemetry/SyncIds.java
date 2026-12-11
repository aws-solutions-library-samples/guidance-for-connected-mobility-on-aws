package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.CollectionScheme;
import com.google.protobuf.CodedOutputStream;

import java.io.IOException;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;

/**
 * Utilities for constructing versioned sync IDs (spec D3).
 *
 * <p>Scheme sync ID format: {@code {name}@{h}}, where {@code h} is the first
 * 12 lower-case hex characters of the SHA-256 of the {@link CollectionScheme}
 * message serialised deterministically with {@code campaign_sync_id} cleared.
 *
 * <p>Identical content always produces the same ID. Any change to the scheme
 * (period, signals, decoder manifest, fetch entries, etc.) produces a new ID.
 * The sync-ID field itself is excluded from the hash so it never feeds back
 * into itself.
 *
 * <p>{@link #baseName} and {@link #tag} split at the <em>last</em> {@code @}.
 * Since the hash portion is hex only (no {@code @}), this is equivalent to
 * splitting at the first {@code @} for well-formed IDs, and correctly handles
 * the edge case where a campaign name somehow contained {@code @} (which
 * {@link CampaignSchemeValidator#validateName} now refuses).
 */
public final class SyncIds {

    private SyncIds() {}

    /**
     * Builds {@code name@hash12} for a {@link CollectionScheme}.
     *
     * @param name   campaign name (must not contain {@code @})
     * @param scheme scheme to hash; {@code campaign_sync_id} is cleared before hashing
     * @return versioned sync ID string
     */
    public static String schemeSyncId(String name, CollectionScheme scheme) {
        CollectionScheme cleared = scheme.toBuilder().clearCampaignSyncId().build();
        byte[] serialized = serializeDeterministic(cleared);
        String hex = sha256hex(serialized);
        return name + "@" + hex.substring(0, 12);
    }

    /**
     * Returns the base name (text before the <em>last</em> {@code @}), or the
     * whole string if there is no {@code @}.
     *
     * <p>Splitting at the last {@code @} is safe because the hash suffix is
     * lowercase hex and can never contain {@code @}.
     */
    public static String baseName(String id) {
        int idx = id.lastIndexOf('@');
        return (idx < 0) ? id : id.substring(0, idx);
    }

    /**
     * Returns the tag (text after the <em>last</em> {@code @}), or {@code null}
     * if there is no {@code @}.
     */
    public static String tag(String id) {
        int idx = id.lastIndexOf('@');
        return (idx < 0) ? null : id.substring(idx + 1);
    }

    // ── Internal helpers ──────────────────────────────────────────────────────

    private static byte[] serializeDeterministic(CollectionScheme scheme) {
        byte[] buf = new byte[scheme.getSerializedSize()];
        try {
            CodedOutputStream cos = CodedOutputStream.newInstance(buf);
            cos.useDeterministicSerialization();
            scheme.writeTo(cos);
        } catch (IOException e) {
            throw new RuntimeException("Failed to serialize CollectionScheme deterministically", e);
        }
        return buf;
    }

    private static String sha256hex(byte[] data) {
        try {
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            byte[] digest = md.digest(data);
            StringBuilder sb = new StringBuilder(64);
            for (byte b : digest) {
                sb.append(String.format("%02x", b));
            }
            return sb.toString();
        } catch (NoSuchAlgorithmException e) {
            throw new RuntimeException("SHA-256 not available", e);
        }
    }
}
