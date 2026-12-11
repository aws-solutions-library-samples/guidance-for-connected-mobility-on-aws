package com.cms.telemetry;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.time.Instant;
import java.util.*;

/**
 * DynamoDB implementation of {@link SyncStatusSink} (spec §D7).
 *
 * <p>Every UpdateItem carries {@code ConditionExpression attribute_exists(#cid)}
 * (using expression attribute name {@code #cid} for {@code campaignId}, which is a
 * reserved word). A {@link ConditionalCheckFailedException} means the row was deleted
 * and is swallowed silently. Any other exception is logged (with sanitised values) and
 * NOT rethrown.
 *
 * <p>All attribute names that could be DynamoDB reserved words are aliased via
 * expression attribute names.
 */
public class DynamoSyncStatusSink implements SyncStatusSink {

    private static final Logger LOG = LoggerFactory.getLogger(DynamoSyncStatusSink.class);

    /** Maximum number of previous sync ID entries kept in {@code previousSyncIds}. */
    private static final int MAX_HISTORY = 10;

    private final DynamoDbClient ddb;
    private final String tableName;
    /** Baseline manifest name: used to decide whether a per-model writeRowSyncId also updates top-level syncId. */
    private final String baselineName;

    private static final int MAX_SYNC_ID_LEN = 200;

    /** Sanitizes and bounds a sync-ID value to {@link #MAX_SYNC_ID_LEN} characters. */
    private static String sanitizeSyncId(String id) {
        if (id == null) return null;
        String s = CampaignSchemeValidator.sanitize(id);
        return s.length() > MAX_SYNC_ID_LEN ? s.substring(0, MAX_SYNC_ID_LEN) : s;
    }

    public DynamoSyncStatusSink(DynamoDbClient ddb, String tableName) {
        this(ddb, tableName, "cms-fleet-v3");
    }

    public DynamoSyncStatusSink(DynamoDbClient ddb, String tableName, String baselineName) {
        this.ddb          = ddb;
        this.tableName    = tableName;
        this.baselineName = baselineName;
    }

    // ─────────────────────────────────────────────────────────────────────────
    // writeCarStatus
    // ─────────────────────────────────────────────────────────────────────────

    @Override
    public boolean writeCarStatus(Map<String, AttributeValue> row, String vin,
                                   CheckinReconciler.CarState state,
                                   long lastCheckinAt,
                                   List<Integer> undecodable,
                                   List<Integer> duplicates) {
        String campaignId = s(row, "campaignId");
        String targetArn  = s(row, "targetArn");
        if (campaignId == null || targetArn == null) return true; // row gone or invalid

        if (targetArn.startsWith("vehicle:")) {
            return writeVehicleRow(campaignId, state, lastCheckinAt, undecodable, duplicates);
        } else if ("all".equals(targetArn)) {
            return writeAllRow(campaignId, vin, state, lastCheckinAt, undecodable, duplicates);
        }
        return true; // other targetArn values: skip silently
    }

    // ─── per-vehicle row ─────────────────────────────────────────────────────

    private boolean writeVehicleRow(String campaignId,
                                     CheckinReconciler.CarState state,
                                     long lastCheckinAt,
                                     List<Integer> undecodable,
                                     List<Integer> duplicates) {
        Map<String, AttributeValue> key = Map.of(
                "campaignId", AttributeValue.fromS(campaignId));

        // Build SET and REMOVE clauses
        // Reserved words used: status, name, until, since — alias them all.
        Map<String, String>         ean  = new LinkedHashMap<>();
        Map<String, AttributeValue> eav  = new LinkedHashMap<>();
        List<String>                sets = new ArrayList<>();
        List<String>                removes = new ArrayList<>();

        ean.put("#cid",  "campaignId");      // existence condition
        ean.put("#ss",   "syncStatus");
        ean.put("#lca",  "lastCheckinAt");
        ean.put("#lsa",  "lastSyncedAt");
        ean.put("#sr",   "syncReason");
        ean.put("#csi",  "carSyncId");
        ean.put("#css",  "carSyncSince");
        ean.put("#uds",  "undecodableSignals");
        ean.put("#dups", "duplicateSignals");

        sets.add("#ss  = :ss");
        eav.put(":ss", AttributeValue.fromS(state.status.name()));

        sets.add("#lca = :lca");
        eav.put(":lca", AttributeValue.fromN(Long.toString(lastCheckinAt)));

        // lastSyncedAt kept for existing UI — ISO-8601 of lastCheckinAt
        sets.add("#lsa = :lsa");
        eav.put(":lsa", AttributeValue.fromS(Instant.ofEpochMilli(lastCheckinAt).toString()));

        if (state.carSyncId != null) {
            sets.add("#csi = :csi");
            eav.put(":csi", AttributeValue.fromS(sanitizeSyncId(state.carSyncId)));
        } else {
            removes.add("#csi");
        }

        if (state.carSyncSince > 0) {
            sets.add("#css = :css");
            eav.put(":css", AttributeValue.fromN(Long.toString(state.carSyncSince)));
        } else {
            removes.add("#css");
        }

        if (state.syncReason != null) {
            sets.add("#sr = :sr");
            eav.put(":sr", AttributeValue.fromS(CampaignSchemeValidator.sanitize(state.syncReason)));
        } else {
            removes.add("#sr");
        }

        if (undecodable != null && !undecodable.isEmpty()) {
            sets.add("#uds = :uds");
            eav.put(":uds", intList(undecodable));
        } else {
            removes.add("#uds");
        }

        if (duplicates != null && !duplicates.isEmpty()) {
            sets.add("#dups = :dups");
            eav.put(":dups", intList(duplicates));
        } else {
            removes.add("#dups");
        }

        String updateExpr = buildUpdateExpression(sets, removes);

        return doUpdate(campaignId, key, updateExpr, ean, eav,
                 "writeCarStatus vehicle campaignId=" + campaignId);
    }

    // ─── `all` row ───────────────────────────────────────────────────────────

    /**
     * For {@code all} rows: writes only {@code lastCheckinAt} (conditional on row existing).
     * Does NOT write the {@code carSync} map or {@code syncedCount}; per-model car counts
     * are computed at read time from the GSI (decisions 2026-12-03 19:49Z).
     */
    private boolean writeAllRow(String campaignId, String vin,
                                 CheckinReconciler.CarState state,
                                 long lastCheckinAt,
                                 List<Integer> undecodable,
                                 List<Integer> duplicates) {
        Map<String, AttributeValue> key = Map.of(
                "campaignId", AttributeValue.fromS(campaignId));

        Map<String, String>         ean = new LinkedHashMap<>();
        Map<String, AttributeValue> eav = new LinkedHashMap<>();
        ean.put("#cid", "campaignId");
        ean.put("#lca", "lastCheckinAt");
        eav.put(":lca", AttributeValue.fromN(Long.toString(lastCheckinAt)));

        return doUpdate(campaignId, key,
                "SET #lca = :lca",
                ean, eav,
                "writeAllRow lastCheckinAt campaignId=" + campaignId);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // writeRowSyncId
    // ─────────────────────────────────────────────────────────────────────────

    @Override
    public boolean writeRowSyncId(Map<String, AttributeValue> row, String newSyncId, long now) {
        String campaignId = s(row, "campaignId");
        if (campaignId == null) return true;

        Map<String, AttributeValue> key = Map.of(
                "campaignId", AttributeValue.fromS(campaignId));

        Map<String, String>         ean = new LinkedHashMap<>();
        Map<String, AttributeValue> eav = new LinkedHashMap<>();
        ean.put("#cid",    "campaignId");
        ean.put("#sid",    "syncId");
        ean.put("#sis",    "syncIdSince");

        eav.put(":sid",  AttributeValue.fromS(sanitizeSyncId(newSyncId)));
        eav.put(":now",  AttributeValue.fromN(Long.toString(now)));

        // Read previous syncId / syncIdSince from the row
        String oldSyncId = s(row, "syncId");

        String updateExpr;
        if (oldSyncId == null) {
            // First time: just SET syncId and syncIdSince, no history entry
            updateExpr = "SET #sid = :sid, #sis = :now";
        } else {
            // Prepend {syncId, since, until} to previousSyncIds (capped at MAX_HISTORY)
            long oldSince = n(row, "syncIdSince");
            List<AttributeValue> existing = prevList(row);

            // Build the new history: new entry at front
            List<AttributeValue> history = new ArrayList<>();
            Map<String, AttributeValue> entry = new LinkedHashMap<>();
            entry.put("syncId", AttributeValue.fromS(sanitizeSyncId(oldSyncId)));
            entry.put("since",  AttributeValue.fromN(Long.toString(oldSince)));
            entry.put("until",  AttributeValue.fromN(Long.toString(now)));
            history.add(AttributeValue.builder().m(entry).build());

            // Add the existing entries, up to MAX_HISTORY - 1 more
            for (int i = 0; i < existing.size() && history.size() < MAX_HISTORY; i++) {
                history.add(existing.get(i));
            }

            // #pids only on this path: DynamoDB refuses a name the expression doesn't use (found by the live test).
            ean.put("#pids", "previousSyncIds");
            eav.put(":pids", AttributeValue.fromL(history));
            updateExpr = "SET #sid = :sid, #sis = :now, #pids = :pids";
        }

        return doUpdate(campaignId, key, updateExpr, ean, eav,
                 "writeRowSyncId campaignId=" + campaignId);
    }

    /**
     * Per-model variant (decisions 2026-12-03 16:00Z W2).
     *
     * <p>For {@code vehicle:{vin}} rows: delegates to the 3-arg overload (top-level syncId).
     * For {@code all} rows:
     * <ul>
     *   <li>Reads existing {@code syncIdByManifest.{manifestBase}} from the row (falls back to
     *       top-level {@code syncId} for migration from pre-per-model state).</li>
     *   <li>Returns {@code true} without writing if the value is unchanged (no-op).</li>
     *   <li>Writes {@code SET syncIdByManifest.#b = {syncId, since}} where {@code #b = manifestBase}.</li>
     *   <li>Also writes top-level {@code syncId}/{@code syncIdSince} when {@code manifestBase == baselineName}.</li>
     *   <li>Appends {@code {syncId, since, until, base}} to {@code previousSyncIds} (capped at {@link #MAX_HISTORY})
     *       if a previous value existed.</li>
     * </ul>
     */
    @Override
    public boolean writeRowSyncId(Map<String, AttributeValue> row, String manifestBase,
                                   String newSyncId, long now) {
        String targetArn = s(row, "targetArn");

        // Vehicle rows: top-level syncId regardless of base
        if (targetArn == null || targetArn.startsWith("vehicle:")) {
            return writeRowSyncId(row, newSyncId, now);
        }

        // `all` rows: per-model submap
        String campaignId = s(row, "campaignId");
        if (campaignId == null) return true;

        // Find existing entry for this base in syncIdByManifest
        String oldSyncId = null;
        long   oldSince  = 0L;
        AttributeValue sbm = row.get("syncIdByManifest");
        if (sbm != null && sbm.m() != null) {
            AttributeValue baseEntry = sbm.m().get(manifestBase);
            if (baseEntry != null && baseEntry.m() != null) {
                AttributeValue existingId = baseEntry.m().get("syncId");
                if (existingId != null && existingId.s() != null) {
                    oldSyncId = existingId.s();
                    AttributeValue existingSince = baseEntry.m().get("since");
                    if (existingSince != null && existingSince.n() != null) {
                        try { oldSince = Long.parseLong(existingSince.n()); }
                        catch (NumberFormatException e) { oldSince = 0L; }
                    }
                }
            }
        }

        // Fall back to top-level syncId for history (migration from pre-per-model state).
        // Only the baseline manifest inherits the pre-per-model top-level syncId;
        // other manifests have no migration history to carry forward (spec S2).
        if (oldSyncId == null && manifestBase.equals(baselineName)) {
            oldSyncId = s(row, "syncId");
            oldSince  = n(row, "syncIdSince");
        }

        // No-op if syncId for this base is unchanged
        if (newSyncId.equals(oldSyncId)) return true;

        Map<String, AttributeValue> key = Map.of(
                "campaignId", AttributeValue.fromS(campaignId));
        Map<String, String>         ean  = new LinkedHashMap<>();
        Map<String, AttributeValue> eav  = new LinkedHashMap<>();
        List<String>                sets = new ArrayList<>();

        ean.put("#cid", "campaignId");   // existence condition
        ean.put("#m",   "syncIdByManifest");

        Map<String, AttributeValue> bmapEntry = new LinkedHashMap<>();
        bmapEntry.put("syncId", AttributeValue.fromS(sanitizeSyncId(newSyncId)));
        bmapEntry.put("since",  AttributeValue.fromN(Long.toString(now)));
        if (sbm == null) {
            // syncIdByManifest is absent on this row.  A single if_not_exists(#m, :fullmap) loses
            // concurrent writes from other bases: the second writer's if_not_exists is a no-op when
            // the first beat it, silently dropping that base.  Two steps:
            //   Step 1: atomically init the map as empty if absent (via a separate UpdateItem).
            //   Step 2: write the nested entry — same path as when sbm != null (below).
            // Return false (retry next check-in) if the init step fails.
            Map<String, String>         initEan = new LinkedHashMap<>();
            Map<String, AttributeValue> initEav = new LinkedHashMap<>();
            initEan.put("#cid", "campaignId");
            initEan.put("#m",   "syncIdByManifest");
            initEav.put(":empty", AttributeValue.fromM(new LinkedHashMap<>()));
            boolean initOk = doUpdate(campaignId, key,
                    "SET #m = if_not_exists(#m, :empty)",
                    initEan, initEav,
                    "writeRowSyncId(4-arg) init-map campaignId=" + campaignId);
            if (!initOk) return false;
        }
        // Parent map exists (or was just initialised): safe to write the nested path.
        ean.put("#b", manifestBase);
        eav.put(":bmap", AttributeValue.fromM(bmapEntry));
        sets.add("#m.#b = :bmap");

        // Also write top-level syncId/syncIdSince when this is the baseline model
        if (manifestBase.equals(baselineName)) {
            ean.put("#sid", "syncId");
            ean.put("#sis", "syncIdSince");
            eav.put(":sid", AttributeValue.fromS(sanitizeSyncId(newSyncId)));
            eav.put(":now", AttributeValue.fromN(Long.toString(now)));
            sets.add("#sid = :sid");
            sets.add("#sis = :now");
        }

        // Append previous value to history (with base field)
        if (oldSyncId != null) {
            List<AttributeValue> existing = prevList(row);
            List<AttributeValue> history  = new ArrayList<>();
            Map<String, AttributeValue> entry = new LinkedHashMap<>();
            entry.put("syncId", AttributeValue.fromS(sanitizeSyncId(oldSyncId)));
            entry.put("since",  AttributeValue.fromN(Long.toString(oldSince)));
            entry.put("until",  AttributeValue.fromN(Long.toString(now)));
            entry.put("base",   AttributeValue.fromS(manifestBase));
            history.add(AttributeValue.fromM(entry));
            for (int i = 0; i < existing.size() && history.size() < MAX_HISTORY; i++) {
                history.add(existing.get(i));
            }
            ean.put("#pids", "previousSyncIds");
            eav.put(":pids", AttributeValue.fromL(history));
            sets.add("#pids = :pids");
        }

        String updateExpr = "SET " + String.join(", ", sets);
        return doUpdate(campaignId, key, updateExpr, ean, eav,
                 "writeRowSyncId(4-arg) campaignId=" + campaignId);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Shared DynamoDB helper
    // ─────────────────────────────────────────────────────────────────────────

    private boolean doUpdate(String campaignId,
                              Map<String, AttributeValue> key,
                              String updateExpression,
                              Map<String, String> ean,
                              Map<String, AttributeValue> eav,
                              String logCtx) {
        try {
            UpdateItemRequest req = UpdateItemRequest.builder()
                    .tableName(tableName)
                    .key(key)
                    .updateExpression(updateExpression)
                    .conditionExpression("attribute_exists(#cid)")
                    .expressionAttributeNames(ean)
                    .expressionAttributeValues(eav.isEmpty() ? null : eav)
                    .build();
            ddb.updateItem(req);
            return true;
        } catch (ConditionalCheckFailedException e) {
            // Row deleted — skip silently (spec §javadoc)
            return true;
        } catch (Exception e) {
            LOG.warn("DynamoSyncStatusSink {} failed: {}",
                     CampaignSchemeValidator.sanitize(logCtx),
                     CampaignSchemeValidator.sanitize(e.getMessage()));
            return false;
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Utilities
    // ─────────────────────────────────────────────────────────────────────────

    private static String s(Map<String, AttributeValue> row, String attr) {
        AttributeValue av = row.get(attr);
        return (av != null && av.s() != null) ? av.s() : null;
    }

    private static long n(Map<String, AttributeValue> row, String attr) {
        AttributeValue av = row.get(attr);
        if (av == null || av.n() == null) return 0L;
        try { return Long.parseLong(av.n()); } catch (NumberFormatException e) { return 0L; }
    }

    /** Returns previousSyncIds as a list of AttributeValue (each wrapping an M map). */
    private static List<AttributeValue> prevList(Map<String, AttributeValue> row) {
        AttributeValue av = row.get("previousSyncIds");
        if (av == null || av.l() == null) return Collections.emptyList();
        List<AttributeValue> result = new ArrayList<>();
        for (AttributeValue item : av.l()) {
            if (item.m() != null) result.add(item);
        }
        return result;
    }

    private static AttributeValue intList(List<Integer> ids) {
        List<AttributeValue> avs = new ArrayList<>(ids.size());
        for (Integer id : ids) avs.add(AttributeValue.fromN(id.toString()));
        return AttributeValue.fromL(avs);
    }

    private static String buildUpdateExpression(List<String> sets, List<String> removes) {
        StringBuilder sb = new StringBuilder();
        if (!sets.isEmpty()) {
            sb.append("SET ").append(String.join(", ", sets));
        }
        if (!removes.isEmpty()) {
            if (sb.length() > 0) sb.append(" ");
            sb.append("REMOVE ").append(String.join(", ", removes));
        }
        return sb.toString();
    }
}
