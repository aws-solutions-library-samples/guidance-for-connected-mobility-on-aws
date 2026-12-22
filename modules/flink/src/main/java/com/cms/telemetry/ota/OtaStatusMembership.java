// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.io.Serializable;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

import com.google.protobuf.InvalidProtocolBufferException;
import com.meridian.ota.v1.WaveAuthorization;

import software.amazon.awssdk.core.ResponseBytes;
import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.GetItemRequest;
import software.amazon.awssdk.services.dynamodb.model.GetItemResponse;
import software.amazon.awssdk.services.s3.S3Client;
import software.amazon.awssdk.services.s3.model.GetObjectRequest;
import software.amazon.awssdk.services.s3.model.GetObjectResponse;
import software.amazon.awssdk.services.s3.model.NoSuchKeyException;

/**
 * Wave membership of the OTA status app (security cycle 1, Group 5S T1): the cars of {@code (campaignId, wave)} are
 * the first {@code m} VINs of the S3 assignment {@code ota/assignments/<campaignId>/wave-<n>.json} (the file the sync
 * app's {@link OtaSyncCampaignSource} loads, same parse), with {@code m} the stored {@code authorizations.<n>
 * .signedVinCount} of the campaign row ({@code services/ota/signing.py} {@code _signed_members}). No stored
 * authorization, no file, a bad {@code m} or {@code m} past the file's end: {@link Members#NONE} (no car is a member).
 * A status is never evidence of membership.
 *
 * <p>The per-operator cache ({@link Cache}, transient) loads a key once, reloads a known key at most once per
 * {@link #RELOAD_MS} on a VIN miss or when a newer authorization {@code issuedAtMs} is seen, and keeps an absent key
 * for {@link #RELOAD_MS} (a stream of made-up campaign ids costs one load per id per minute).
 */
public final class OtaStatusMembership {

    /** Campaign-row attribute names of the links copied into {@code ota-vehicle-status} (D-223c). */
    public static final String SOFTWARE_CAMPAIGN_ID = "softwareCampaignId";
    public static final String RECALL_CAMPAIGN_ID = "recallCampaignId";

    /** Minimum time between two loads of one key (negative cache and VIN-miss reload). */
    public static final long RELOAD_MS = 60_000L;
    /** Most keys one operator caches; the least recently used goes first. */
    static final int MAX_KEYS = 50_000;

    private OtaStatusMembership() {
    }

    /** The members of one wave as signed. */
    public static final class Members implements Serializable {
        private static final long serialVersionUID = 1L;
        /** No authorization or no valid assignment: nobody is a member. */
        public static final Members NONE = new Members(Collections.emptySet(), 0, 0L, "", "");

        private final Set<String> vins;
        /** The stored {@code signedVinCount}; 0 for {@link #NONE}. */
        public final int signedVinCount;
        /** The stored authorization's {@code issued_at_ms}; 0 when unknown. */
        public final long issuedAtMs;
        /**
         * The campaign row's {@code softwareCampaignId} (D-223c); "" when the row has none. From the server-side
         * campaign record only, never from a status. Links are immutable after create, so they are cached with the
         * membership.
         */
        public final String softwareCampaignId;
        /** The campaign row's {@code recallCampaignId} (D-223c); "" when the row has none. */
        public final String recallCampaignId;

        Members(Set<String> vins, int signedVinCount, long issuedAtMs, String softwareCampaignId,
                String recallCampaignId) {
            this.vins = vins;
            this.signedVinCount = signedVinCount;
            this.issuedAtMs = issuedAtMs;
            this.softwareCampaignId = softwareCampaignId == null ? "" : softwareCampaignId;
            this.recallCampaignId = recallCampaignId == null ? "" : recallCampaignId;
        }

        /** True if this wave has a valid signed membership. */
        public boolean known() {
            return signedVinCount > 0;
        }

        public boolean contains(String vin) {
            return vin != null && vins.contains(vin);
        }

        /**
         * The members for a stored authorization of {@code signedVinCount} over {@code assignment} (the file's VINs in
         * order): the first {@code signedVinCount}; {@link #NONE} unless {@code 1 <= signedVinCount <= size}.
         */
        public static Members of(List<String> assignment, long signedVinCount, long issuedAtMs) {
            return of(assignment, signedVinCount, issuedAtMs, "", "");
        }

        /** As {@link #of(List, long, long)}, carrying the campaign row's links ("" or null when absent). */
        public static Members of(List<String> assignment, long signedVinCount, long issuedAtMs,
                String softwareCampaignId, String recallCampaignId) {
            if (assignment == null || signedVinCount < 1 || signedVinCount > assignment.size()) {
                return NONE;
            }
            int m = (int) signedVinCount;
            Set<String> vins = new LinkedHashSet<>(assignment.subList(0, m));
            if (vins.size() != m) {
                return NONE; // a duplicate VIN in the signed prefix: the count would never be reached honestly
            }
            return new Members(Collections.unmodifiableSet(vins), m, issuedAtMs, softwareCampaignId,
                    recallCampaignId);
        }
    }

    /** One load of a wave's membership; throws on a read failure (not on an absent row or file). */
    public interface Loader extends Serializable {
        Members load(String campaignId, int wave) throws Exception;

        /** Creates clients (operator {@code open}); fails closed on a missing configuration. */
        default void open() {
        }

        default void close() {
        }
    }

    /** A loader that finds no members anywhere (fail closed when no source is configured). */
    public static final Loader NO_MEMBERS = (campaignId, wave) -> Members.NONE;

    /** The deployed source: the campaign row's stored authorization and the wave's S3 assignment. */
    public static final class Aws implements Loader {
        private static final long serialVersionUID = 1L;
        private final String campaignsTable;
        private final String bucket;
        private final String region;
        private transient DynamoDbClient ddb;
        private transient S3Client s3;

        public Aws(String campaignsTable, String bucket, String region) {
            if (campaignsTable == null || campaignsTable.isEmpty()) {
                throw new IllegalArgumentException("ota.campaigns.table is empty");
            }
            this.campaignsTable = campaignsTable;
            this.bucket = bucket == null ? "" : bucket;
            this.region = region;
        }

        /** Tests only: a loader over the given clients ({@link #open} keeps them). */
        static Aws withClients(String campaignsTable, String bucket, DynamoDbClient ddb, S3Client s3) {
            Aws a = new Aws(campaignsTable, bucket, "us-west-2");
            a.ddb = ddb;
            a.s3 = s3;
            return a;
        }

        @Override
        public void open() {
            if (bucket.isEmpty()) {
                // Fail closed at start: without the assignment no car is a member of any wave.
                throw new IllegalStateException("ota.assignments.bucket is empty");
            }
            if (ddb == null) {
                ddb = DynamoDbClient.builder().region(Region.of(region)).build();
            }
            if (s3 == null) {
                s3 = S3Client.builder().region(Region.of(region)).build();
            }
        }

        @Override
        public Members load(String campaignId, int wave) throws Exception {
            GetItemResponse r = ddb.getItem(GetItemRequest.builder()
                    .tableName(campaignsTable)
                    .key(Map.of("campaignId", AttributeValue.builder().s(campaignId).build()))
                    .consistentRead(true)
                    // The wave's stored authorization plus the campaign's links (D-223c), one consistent read.
                    .projectionExpression("#a.#w, #sw, #rc")
                    .expressionAttributeNames(Map.of("#a", "authorizations", "#w", Integer.toString(wave),
                            "#sw", SOFTWARE_CAMPAIGN_ID, "#rc", RECALL_CAMPAIGN_ID))
                    .build());
            Map<String, AttributeValue> item = r.hasItem() && r.item() != null ? r.item() : Map.of();
            Stored stored = Stored.of(item, wave);
            if (stored == null) {
                return Members.NONE;
            }
            List<String> assignment;
            try {
                ResponseBytes<GetObjectResponse> obj = s3.getObjectAsBytes(GetObjectRequest.builder()
                        .bucket(bucket)
                        .key("ota/assignments/" + campaignId + "/wave-" + wave + ".json")
                        .build());
                assignment = OtaSyncRecords.parseAssignment(obj.asByteArray());
            } catch (NoSuchKeyException none) {
                return Members.NONE;
            } catch (java.io.IOException malformed) {
                return Members.NONE;
            }
            return Members.of(assignment, stored.signedVinCount, stored.issuedAtMs, link(item, SOFTWARE_CAMPAIGN_ID),
                    link(item, RECALL_CAMPAIGN_ID));
        }

        /** A link attribute of the campaign row as a string; "" when absent or not a string (validated at write). */
        private static String link(Map<String, AttributeValue> item, String name) {
            AttributeValue v = item.get(name);
            return v == null || v.s() == null ? "" : v.s();
        }

        @Override
        public void close() {
            if (ddb != null) {
                ddb.close();
            }
            if (s3 != null) {
                s3.close();
            }
        }
    }

    /** {@code authorizations.<wave>} of a campaign row: its {@code signedVinCount} and {@code issued_at_ms}. */
    static final class Stored {
        final long signedVinCount;
        final long issuedAtMs;

        private Stored(long signedVinCount, long issuedAtMs) {
            this.signedVinCount = signedVinCount;
            this.issuedAtMs = issuedAtMs;
        }

        /** Null when the row has no stored authorization for {@code wave} or it is malformed. */
        static Stored of(Map<String, AttributeValue> item, int wave) {
            AttributeValue auths = item.get("authorizations");
            if (auths == null || !auths.hasM()) {
                return null;
            }
            AttributeValue a = auths.m().get(Integer.toString(wave));
            if (a == null || !a.hasM()) {
                return null;
            }
            AttributeValue count = a.m().get("signedVinCount");
            long m;
            try {
                m = new java.math.BigDecimal(count.n()).longValueExact();
            } catch (RuntimeException malformed) {
                return null;
            }
            long issued = 0L;
            AttributeValue bytes = a.m().get("authorizationBytes");
            if (bytes == null || bytes.b() == null) {
                return null;
            }
            try {
                issued = WaveAuthorization.parseFrom(bytes.b().asByteArray()).getIssuedAtMs();
            } catch (InvalidProtocolBufferException malformed) {
                return null;
            }
            return new Stored(m, issued);
        }
    }

    /** Per-operator cache over a {@link Loader}; not state (rebuilt after a restore). Not thread-safe. */
    public static final class Cache {
        private static final class Entry {
            final Members members;
            final long loadedAtMs;

            Entry(Members members, long loadedAtMs) {
                this.members = members;
                this.loadedAtMs = loadedAtMs;
            }
        }

        private final Loader loader;
        private final Map<String, Entry> entries = new LinkedHashMap<String, Entry>(16, 0.75f, true) {
            private static final long serialVersionUID = 1L;

            @Override
            protected boolean removeEldestEntry(Map.Entry<String, Entry> eldest) {
                return size() > MAX_KEYS;
            }
        };

        public Cache(Loader loader) {
            if (loader == null) {
                throw new IllegalArgumentException("membership loader is required");
            }
            this.loader = loader;
        }

        private static String key(String campaignId, int wave) {
            return campaignId + "#" + wave;
        }

        private Members load(String key, String campaignId, int wave, long nowMs) throws Exception {
            Members m = loader.load(campaignId, wave);
            if (m == null) {
                m = Members.NONE;
            }
            entries.put(key, new Entry(m, nowMs));
            return m;
        }

        /**
         * The members of {@code (campaignId, wave)} at processing time {@code nowMs}: loaded on first use; an absent
         * key is reloaded at most once per {@link #RELOAD_MS}. A load failure throws (nothing cached).
         */
        public Members members(String campaignId, int wave, long nowMs) throws Exception {
            String k = key(campaignId, wave);
            Entry e = entries.get(k);
            if (e == null || (!e.members.known() && nowMs - e.loadedAtMs >= RELOAD_MS)) {
                return load(k, campaignId, wave, nowMs);
            }
            return e.members;
        }

        /**
         * True if {@code vin} is a member of {@code (campaignId, wave)}; a miss on a known key reloads it at most once
         * per {@link #RELOAD_MS} (a wave re-signed over more cars).
         */
        public boolean isMember(String campaignId, int wave, String vin, long nowMs) throws Exception {
            return membersFor(campaignId, wave, vin, nowMs) != null;
        }

        /**
         * The {@link Members} of {@code (campaignId, wave)} if {@code vin} is a member (same lookup and reload rule as
         * {@link #isMember}), else null. The caller reads the campaign's links from it (D-223c).
         */
        public Members membersFor(String campaignId, int wave, String vin, long nowMs) throws Exception {
            if (wave < 0) {
                return null;
            }
            Members m = members(campaignId, wave, nowMs);
            if (m.contains(vin)) {
                return m;
            }
            Entry e = entries.get(key(campaignId, wave));
            if (m.known() && e != null && nowMs - e.loadedAtMs >= RELOAD_MS) {
                Members reloaded = load(key(campaignId, wave), campaignId, wave, nowMs);
                return reloaded.contains(vin) ? reloaded : null;
            }
            return null;
        }

        /** A newer authorization of the wave was seen ({@code WaveOpened}): the next lookup reloads. */
        public void onAuthorization(String campaignId, int wave, long issuedAtMs) {
            String k = key(campaignId, wave);
            Entry e = entries.get(k);
            if (e != null && issuedAtMs > e.members.issuedAtMs) {
                entries.remove(k);
            }
        }
    }
}
