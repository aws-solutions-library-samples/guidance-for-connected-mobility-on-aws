package com.cms.telemetry;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.util.*;
import java.util.function.LongSupplier;
import java.util.function.Predicate;

/**
 * Per-vehicle campaign status sink that writes to a dedicated DynamoDB status table
 * (spec 2026-12-01-fwe-per-model-manifests D6).
 *
 * <p>Item: pk {@code vehicleId} = VIN, sk {@code CAMPAIGN#{campaignId}}, attributes per D6,
 * {@code ttl} = now/1000 + ttlSeconds.
 *
 * <p>Only writes when {@code campaignInCache} returns true for the campaign ID.
 * Client errors are logged and false is returned; never thrown.
 * {@link #writeRowSyncId} writes nothing and returns true.
 */
final class VehicleCampaignStatusSink implements SyncStatusSink {

    private static final Logger LOG = LoggerFactory.getLogger(VehicleCampaignStatusSink.class);
    private static final int MAX_HISTORY   = 10;
    private static final int MAX_SYNC_ID_LEN = 200;

    private final DynamoDbClient ddb;
    private final String statusTable;
    private final Predicate<String> campaignInCache;
    private final LongSupplier clockMs;
    private final long ttlSeconds;

    VehicleCampaignStatusSink(DynamoDbClient ddb, String statusTable,
                              Predicate<String> campaignInCache,
                              LongSupplier clockMs, long ttlSeconds) {
        this.ddb             = ddb;
        this.statusTable     = statusTable;
        this.campaignInCache = campaignInCache;
        this.clockMs         = clockMs;
        this.ttlSeconds      = ttlSeconds;
    }

    // ─────────────────────────────────────────────────────────────────────────
    // SyncStatusSink — 6-arg: delegates with null context
    // ─────────────────────────────────────────────────────────────────────────

    @Override
    public boolean writeCarStatus(Map<String, AttributeValue> row, String vin,
                                  CheckinReconciler.CarState state, long lastCheckinAt,
                                  List<Integer> undecodable, List<Integer> duplicates) {
        return writeCarStatus(row, vin, state, lastCheckinAt, undecodable, duplicates,
                new CarManifestContext(null, null, null));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // SyncStatusSink — 7-arg: main implementation
    // ─────────────────────────────────────────────────────────────────────────

    @Override
    public boolean writeCarStatus(Map<String, AttributeValue> row, String vin,
                                  CheckinReconciler.CarState state, long lastCheckinAt,
                                  List<Integer> undecodable, List<Integer> duplicates,
                                  CarManifestContext ctx) {
        String campaignId = s(row, "campaignId");
        if (campaignId == null) return true;
        if (!campaignInCache.test(campaignId)) return true;  // not in cache: skip

        try {
            long nowMs  = clockMs.getAsLong();
            long ttlVal = nowMs / 1000 + ttlSeconds;

            // Read existing item to preserve syncId history
            Map<String, AttributeValue> existing = readExisting(vin, "CAMPAIGN#" + campaignId);

            // Build item
            Map<String, AttributeValue> item = new LinkedHashMap<>();

            // Keys
            item.put("vehicleId",   AttributeValue.fromS(vin));
            item.put("sk",          AttributeValue.fromS("CAMPAIGN#" + campaignId));
            item.put("campaignId",  AttributeValue.fromS(campaignId));  // GSI

            // Names from row
            String campaignName = s(row, "campaignName");
            if (campaignName != null) {
                item.put("campaignName", AttributeValue.fromS(CampaignSchemeValidator.sanitize(campaignName)));
            }

            // Sync state
            item.put("syncStatus", AttributeValue.fromS(state.status.name()));

            if (state.syncReason != null) {
                item.put("syncReason", AttributeValue.fromS(CampaignSchemeValidator.sanitize(state.syncReason)));
            }

            if (state.carSyncId != null) {
                item.put("carSyncId", AttributeValue.fromS(sanitizeSyncId(state.carSyncId)));
            }

            if (state.carSyncSince > 0) {
                item.put("carSyncSince", AttributeValue.fromN(Long.toString(state.carSyncSince)));
            }

            item.put("lastCheckinAt", AttributeValue.fromN(Long.toString(lastCheckinAt)));

            // Undecodable signals
            if (undecodable != null && !undecodable.isEmpty()) {
                List<AttributeValue> avs = new ArrayList<>(undecodable.size());
                for (Integer id : undecodable) avs.add(AttributeValue.fromN(id.toString()));
                item.put("undecodableSignals", AttributeValue.fromL(avs));
            }

            // Manifest context
            if (ctx != null) {
                if (ctx.modelManifestName != null) {
                    item.put("modelManifestName",
                            AttributeValue.fromS(CampaignSchemeValidator.sanitize(ctx.modelManifestName)));
                }
                if (ctx.decoderManifestSyncId != null) {
                    item.put("decoderManifestSyncId",
                            AttributeValue.fromS(sanitizeSyncId(ctx.decoderManifestSyncId)));
                }
                if (ctx.manifestFallback != null) {
                    item.put("manifestFallback",
                            AttributeValue.fromS(CampaignSchemeValidator.sanitize(ctx.manifestFallback)));
                }
            }

            // restrictToDecoderManifest from row
            String pin = s(row, "restrictToDecoderManifest");
            if (pin != null) {
                item.put("restrictToDecoderManifest",
                        AttributeValue.fromS(CampaignSchemeValidator.sanitize(pin)));
            }

            // TTL
            item.put("ttl", AttributeValue.fromN(Long.toString(ttlVal)));

            // syncId / syncIdSince / previousSyncIds from ctx.schemeSyncId
            String newSchemeSyncId = (ctx != null) ? ctx.schemeSyncId : null;
            if (newSchemeSyncId != null) {
                applySchemeHistory(item, existing, sanitizeSyncId(newSchemeSyncId), nowMs);
            } else {
                // S3: NOT_SENT write (schemeSyncId null) — carry forward existing history rather
                // than erasing syncId/syncIdSince/previousSyncIds with the PutItem replacement.
                AttributeValue storedSyncId = existing.get("syncId");
                if (storedSyncId != null) {
                    item.put("syncId", storedSyncId);
                    AttributeValue storedSince = existing.get("syncIdSince");
                    if (storedSince != null) item.put("syncIdSince", storedSince);
                    AttributeValue storedPrev = existing.get("previousSyncIds");
                    if (storedPrev != null && storedPrev.l() != null && !storedPrev.l().isEmpty()) {
                        item.put("previousSyncIds", storedPrev);
                    }
                }
            }

            ddb.putItem(PutItemRequest.builder()
                    .tableName(statusTable)
                    .item(item)
                    .build());
            return true;

        } catch (Exception e) {
            LOG.warn("VehicleCampaignStatusSink writeCarStatus failed vin={} campaignId={}: {}",
                    CampaignSchemeValidator.sanitize(vin),
                    CampaignSchemeValidator.sanitize(campaignId),
                    CampaignSchemeValidator.sanitize(e.getMessage()));
            return false;
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // SyncStatusSink — writeRowSyncId: no-op per spec D6
    // ─────────────────────────────────────────────────────────────────────────

    @Override
    public boolean writeRowSyncId(Map<String, AttributeValue> row, String newSyncId, long now) {
        return true;  // no-op: campaign row sync IDs are DynamoSyncStatusSink's business
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Helpers
    // ─────────────────────────────────────────────────────────────────────────

    /**
     * Reads the previously-stored item from DDB (to preserve syncId history).
     * Returns an empty map when not found. Throws on DDB error (caller's try-catch
     * returns false, skipping the write rather than resetting history — S3).
     */
    private Map<String, AttributeValue> readExisting(String vin, String sk) {
        GetItemResponse resp = ddb.getItem(GetItemRequest.builder()
                .tableName(statusTable)
                .key(Map.of(
                        "vehicleId", AttributeValue.fromS(vin),
                        "sk",        AttributeValue.fromS(sk)))
                .build());
        Map<String, AttributeValue> item = resp.item();
        return (item != null && !item.isEmpty()) ? item : Collections.emptyMap();
    }

    /**
     * Package-private static reader used by {@link CampaignSyncProcessor#seedFromRow} (W2).
     * Throws on DDB error so {@code reconcileCheckin} can catch and skip the row for this
     * check-in rather than seeding a first-observation write that could reset
     * {@code carSyncSince} (FG8.4b MUST 2).
     */
    static Map<String, AttributeValue> readStatusItem(DynamoDbClient ddb, String statusTable,
                                                       String vin, String sk) {
        GetItemResponse resp = ddb.getItem(GetItemRequest.builder()
                .tableName(statusTable)
                .key(Map.of(
                        "vehicleId", AttributeValue.fromS(vin),
                        "sk",        AttributeValue.fromS(sk)))
                .build());
        Map<String, AttributeValue> item = resp.item();
        return (item != null && !item.isEmpty()) ? item : Collections.emptyMap();
    }

    /**
     * Writes {@code syncId}, {@code syncIdSince}, and optionally {@code previousSyncIds} onto {@code item}
     * based on the existing stored item and the new scheme sync ID.
     * <ul>
     *   <li>First write: set syncId = newSyncId, syncIdSince = nowMs.</li>
     *   <li>Unchanged: keep existing syncId and syncIdSince.</li>
     *   <li>Changed: update syncId, syncIdSince = nowMs, prepend old entry to previousSyncIds.</li>
     * </ul>
     */
    private static void applySchemeHistory(Map<String, AttributeValue> item,
                                            Map<String, AttributeValue> existing,
                                            String newSyncId,
                                            long nowMs) {
        String oldSyncId = s(existing, "syncId");
        item.put("syncId", AttributeValue.fromS(newSyncId));

        if (oldSyncId == null) {
            // First write
            item.put("syncIdSince", AttributeValue.fromN(Long.toString(nowMs)));
            // No previousSyncIds
        } else if (oldSyncId.equals(newSyncId)) {
            // Unchanged — preserve existing syncIdSince (do not update)
            String oldSince = n(existing, "syncIdSince");
            item.put("syncIdSince", AttributeValue.fromN(oldSince));
            // Carry forward existing previousSyncIds if any
            AttributeValue prev = existing.get("previousSyncIds");
            if (prev != null && prev.l() != null && !prev.l().isEmpty()) {
                item.put("previousSyncIds", prev);
            }
        } else {
            // Changed — update syncId/syncIdSince, prepend old entry
            item.put("syncIdSince", AttributeValue.fromN(Long.toString(nowMs)));

            String oldSince = n(existing, "syncIdSince");
            Map<String, AttributeValue> entry = new LinkedHashMap<>();
            entry.put("syncId", AttributeValue.fromS(oldSyncId));
            entry.put("since",  AttributeValue.fromN(oldSince));

            List<AttributeValue> history = new ArrayList<>();
            history.add(AttributeValue.fromM(entry));

            AttributeValue prevAv = existing.get("previousSyncIds");
            if (prevAv != null && prevAv.l() != null) {
                for (AttributeValue e : prevAv.l()) {
                    if (history.size() >= MAX_HISTORY) break;
                    if (e.m() != null) history.add(e);
                }
            }
            item.put("previousSyncIds", AttributeValue.fromL(history));
        }
    }

    private static String s(Map<String, AttributeValue> m, String k) {
        AttributeValue av = m.get(k);
        return (av != null && av.s() != null) ? av.s() : null;
    }

    private static String n(Map<String, AttributeValue> m, String k) {
        AttributeValue av = m.get(k);
        return (av != null && av.n() != null) ? av.n() : "0";
    }

    private static String sanitizeSyncId(String id) {
        if (id == null) return null;
        String s = CampaignSchemeValidator.sanitize(id);
        return s.length() > MAX_SYNC_ID_LEN ? s.substring(0, MAX_SYNC_ID_LEN) : s;
    }
}
