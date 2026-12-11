// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
/*
 * DynamoDB store for FWE Last Known State state-template synchronisation.
 *
 * Implements the DynamoDB access layer for T3.2b (the guarded check-in call):
 *   - desired set assembly (built-ins + per-car assignments, 60 s caches)
 *   - SYNC item read/write  (cms-{stage}-lks-vehicle-state pk=vin, sk=SYNC)
 *   - TEMPLATE# status write (pk=vin, sk=TEMPLATE#{name})
 *
 * Uses AWS SDK v2 DynamoDbClient (low-level), consistent with DynamoSyncStatusSink.
 *
 * Writes ONLY SYNC and TEMPLATE# items in the vehicle-state table.
 * SESSION# and SIGNAL# items are owned by the commands Lambda and ingest Lambda.
 *
 * Attribute-name constants mirror services/_shared/lks_items.py.
 * A parity test (LksSyncStoreTest.testParityWithLksItemsPy) pins every constant.
 *
 * Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D6, Design B, tasks T3.2a.
 */
package com.cms.telemetry;

import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.time.OffsetDateTime;
import java.time.format.DateTimeParseException;
import java.util.*;

/**
 * DynamoDB store for LKS state-template synchronisation.
 *
 * <p>Thread-safety: not thread-safe. The CampaignSyncProcessor runs at
 * parallelism 1, so a single instance per JVM is the expected usage.
 */
public final class LksSyncStore {

    // ── cms-{stage}-state-templates attribute names (mirror lks_items.py) ────

    /** Partition-key attribute name for the state-templates table. */
    public static final String TEMPLATES_PK           = "pk";
    /** Sort-key attribute name for the state-templates table. */
    public static final String TEMPLATES_SK           = "sk";
    /** Prefix prepended to a template name to form the state-templates PK. */
    public static final String TEMPLATE_PK_PREFIX     = "TEMPLATE#";
    /** Sort-key value for a template definition (DEF) row. */
    public static final String DEF_SK                 = "DEF";
    /** Prefix prepended to a vehicleId to form an ASSIGN sort key. */
    public static final String ASSIGN_SK_PREFIX       = "ASSIGN#";
    /** GSI name on the state-templates table whose partition key is {@code vin}. */
    public static final String VIN_INDEX              = "vin-index";

    // DEF fields
    /** Template name. */
    public static final String F_NAME                 = "name";
    /** Sorted list of integer signal IDs (DynamoDB L of N). */
    public static final String F_SIGNAL_IDS           = "signalIds";
    /** Boolean: true when the template is a system built-in. */
    public static final String F_BUILT_IN             = "builtIn";
    /** Boolean: true when the template is automatically deployed to every FWE car. */
    public static final String F_AUTO_DEPLOY          = "autoDeploy";
    /** Map: {@code {"periodic": {"periodMs": N}}} or {@code {"onChange": {}}}. */
    public static final String F_DEFAULT_STRATEGY     = "defaultStrategy";

    // ASSIGN fields
    /** VIN of the assigned vehicle (also the vin-index GSI partition key). */
    public static final String F_VIN                  = "vin";
    /** Assignment strategy map (same shape as {@link #F_DEFAULT_STRATEGY}). */
    public static final String F_STRATEGY             = "strategy";
    /** ISO-8601 epoch when the assignment was created. */
    public static final String F_ASSIGNED_AT          = "assignedAt";

    // ── cms-{stage}-lks-vehicle-state attribute names (mirror lks_items.py) ──

    /** Partition-key attribute name for the vehicle-state table (the car's VIN). */
    public static final String STATE_PK               = "vin";
    /** Sort-key attribute name for the vehicle-state table. */
    public static final String STATE_SK               = "sk";
    /** Sort-key value for the SYNC item. */
    public static final String SYNC_SK                = "SYNC";
    /** Sort-key prefix for per-template status items. */
    public static final String STATUS_SK_PREFIX       = "TEMPLATE#";
    /** Sort-key prefix for session items (owned by the commands Lambda; not written here). */
    public static final String SESSION_SK_PREFIX      = "SESSION#";
    /** Sort-key prefix for signal items (owned by the ingest Lambda; not written here). */
    public static final String SIGNAL_SK_PREFIX       = "SIGNAL#";
    /** DynamoDB TTL attribute (epoch seconds). */
    public static final String F_TTL                  = "ttl";

    // SYNC fields
    /**
     * Map from sync ID → sent-entry map (ingest Lambda reads this to validate incoming data).
     *
     * <p>Keys in the sent-entry map: {@link #SENT_TEMPLATE}, {@link #SENT_SIGNAL_IDS},
     * {@link #SENT_MANIFEST}, {@link #SENT_AT}.
     */
    public static final String F_SENT                 = "sent";
    /** Template name in a sent-entry map. Ingest reads: {@code sent_entry.get("template")}. */
    public static final String SENT_TEMPLATE          = "template";
    /** Signal IDs list in a sent-entry map. Ingest reads: {@code sent_entry.get("signalIds")}. */
    public static final String SENT_SIGNAL_IDS        = "signalIds";
    /** Manifest sync ID in a sent-entry map. Ingest reads: {@code sent_entry.get("manifest")}. */
    public static final String SENT_MANIFEST          = "manifest";
    /** Send epoch-ms in a sent-entry map. */
    public static final String SENT_AT                = "sentAt";
    /** FWE StateTemplates version last sent to this car. */
    public static final String F_LAST_VERSION         = "lastVersion";
    /** Epoch-ms of the last StateTemplates send. */
    public static final String F_LAST_SENT_AT         = "lastSentAt";
    /** Decoder-manifest sync ID present in the last StateTemplates message. */
    public static final String F_LAST_SENT_MANIFEST   = "lastSentManifest";
    /** Set of LKS sync IDs the car reported in its most-recent check-in. */
    public static final String F_HELD_IDS             = "heldIds";
    /** Epoch-ms when the car's held set went from empty to non-empty. */
    public static final String F_HELD_SINCE           = "heldSince";
    /**
     * Epoch-ms of the last check-in received from this car.
     *
     * <p>Read by the commands Lambda to decide whether the car is connected
     * (spec § D7 step 6; {@code lks_items.F_LAST_CHECKIN_AT}).
     */
    public static final String F_LAST_CHECKIN_AT      = "lastCheckinAt";

    // TEMPLATE# status fields
    /** Current sync ID sent to this car for this template. */
    public static final String F_SYNC_ID              = "syncId";
    /** Sync status string (HEALTHY / PENDING / MISSING / OUTDATED / NOT_SENT). */
    public static final String F_SYNC_STATUS          = "syncStatus";
    /** Sync ID the car last reported holding. */
    public static final String F_CAR_SYNC_ID          = "carSyncId";
    /** Epoch-ms when the car started holding {@link #F_CAR_SYNC_ID}. */
    public static final String F_CAR_SYNC_SINCE       = "carSyncSince";
    /** Human-readable reason for a non-HEALTHY status. */
    public static final String F_SYNC_REASON          = "syncReason";
    /** List of signal IDs the car's manifest cannot decode for this template. */
    public static final String F_UNDECODABLE_SIGNALS  = "undecodableSignals";

    // ── Internal constants ────────────────────────────────────────────────────

    /**
     * Attribute name for unconfirmed-send count in the SYNC item.
     * Not in lks_items.py (Java-only internal field).
     */
    static final String UNCONFIRMED_SENDS             = "unconfirmedSends";

    /** TTL for SYNC and TEMPLATE# items: 30 days in seconds (spec § D10). */
    static final long ITEM_TTL_SECONDS   = 30L * 86_400L;
    /** Cache lifetime for built-in and assignment reads: 60 s in ms (spec § D6). */
    static final long CACHE_TTL_MS       = 60_000L;

    // ── Fields ────────────────────────────────────────────────────────────────

    private final DynamoDbClient ddb;
    /** Name of the {@code cms-{stage}-state-templates} table. */
    private final String templatesTable;
    /** Name of the {@code cms-{stage}-lks-vehicle-state} table. */
    private final String vehicleStateTable;

    /** Cached list of built-in desired templates. Null until first load. */
    private List<StateTemplateSync.Desired> cachedBuiltIns;
    /** Clock reading (epoch ms) when {@link #cachedBuiltIns} was last refreshed. */
    private long cachedBuiltInsAt = Long.MIN_VALUE;

    /** Per-VIN cache of assignment desired templates. */
    private final Map<String, CachedAssignments> assignmentCache = new LinkedHashMap<>();

    // ── Constructor ───────────────────────────────────────────────────────────

    /**
     * Constructs a store with its two DynamoDB table names.
     *
     * @param ddb               AWS SDK v2 DynamoDB client
     * @param templatesTable    name of the state-templates table
     * @param vehicleStateTable name of the lks-vehicle-state table
     */
    public LksSyncStore(DynamoDbClient ddb, String templatesTable, String vehicleStateTable) {
        this.ddb               = ddb;
        this.templatesTable    = templatesTable;
        this.vehicleStateTable = vehicleStateTable;
    }

    // ── desiredFor ────────────────────────────────────────────────────────────

    /**
     * Returns the desired template set for {@code vin} at time {@code now}.
     *
     * <p>Built-in templates ({@code autoDeploy=true}) are loaded by scanning the
     * state-templates table once every {@link #CACHE_TTL_MS} ms and cached.
     *
     * <p>Per-car assignments are loaded by querying the {@code vin-index} GSI and,
     * for each assignment, fetching the corresponding DEF item.  Any ASSIGN row
     * whose DEF is missing is silently skipped (the template was deleted).
     * Assignment results are also cached per VIN for {@link #CACHE_TTL_MS} ms.
     *
     * @param vin car's thing name
     * @param now current epoch-ms (injected; never read from the system clock)
     * @return unmodifiable list of desired templates for this car
     */
    public List<StateTemplateSync.Desired> desiredFor(String vin, long now) {
        // Built-ins (60 s cache shared across all VINs)
        if (cachedBuiltIns == null || (now - cachedBuiltInsAt) >= CACHE_TTL_MS) {
            cachedBuiltIns = scanBuiltIns();
            cachedBuiltInsAt = now;
        }

        // Per-VIN assignments (60 s cache per VIN)
        CachedAssignments ca = assignmentCache.get(vin);
        if (ca == null || (now - ca.cachedAt) >= CACHE_TTL_MS) {
            List<StateTemplateSync.Desired> assignments = queryAssignments(vin);
            ca = new CachedAssignments(assignments, now);
            assignmentCache.put(vin, ca);
        }

        List<StateTemplateSync.Desired> result = new ArrayList<>(cachedBuiltIns);
        result.addAll(ca.desired);
        return Collections.unmodifiableList(result);
    }

    // ── readSync ──────────────────────────────────────────────────────────────

    /**
     * Reads the {@code SYNC} item for {@code vin} from the vehicle-state table.
     *
     * <p>Uses a consistent read so the ingest Lambda and the processor always
     * see the most-recent sent map.
     *
     * @param vin car's thing name
     * @return persisted {@link StateTemplateSync.SyncRecord}, or {@code null} when absent
     */
    public StateTemplateSync.SyncRecord readSync(String vin) {
        GetItemResponse resp = ddb.getItem(GetItemRequest.builder()
                .tableName(vehicleStateTable)
                .key(Map.of(
                        STATE_PK, AttributeValue.fromS(vin),
                        STATE_SK, AttributeValue.fromS(SYNC_SK)))
                .consistentRead(true)
                .build());

        Map<String, AttributeValue> item = resp.item();
        if (item == null || item.isEmpty()) {
            return null;
        }
        return parseSyncItem(item);
    }

    // ── writeSync ─────────────────────────────────────────────────────────────

    /**
     * Writes the {@code SYNC} item for {@code vin} to the vehicle-state table.
     *
     * <p>Writes only the {@code SYNC} sort key; never writes {@code SESSION#} or
     * {@code SIGNAL#} items.
     *
     * <p>The {@code sent} map is serialised exactly as the ingest Lambda
     * ({@code ingest_core.plan_message}) expects: each entry is a DynamoDB map
     * with keys {@link #SENT_TEMPLATE}, {@link #SENT_SIGNAL_IDS},
     * {@link #SENT_MANIFEST}, and {@link #SENT_AT}.
     *
     * <p>TTL is set to {@code now/1000 + }{@link #ITEM_TTL_SECONDS} (30 days,
     * spec § D10).
     *
     * @param vin           car's thing name
     * @param record        SYNC record produced by {@link StateTemplateSync#plan}
     * @param lastCheckinAt epoch-ms of the most-recent check-in (read by the commands
     *                      Lambda as {@code lks_items.F_LAST_CHECKIN_AT})
     * @param now           current epoch-ms (used for TTL computation)
     */
    public void writeSync(String vin,
                          StateTemplateSync.SyncRecord record,
                          long lastCheckinAt,
                          long now) {
        long ttl = now / 1000L + ITEM_TTL_SECONDS;

        // heldIds: stored as a DynamoDB List of S (DynamoDB rejects empty String Sets)
        List<AttributeValue> heldList = new ArrayList<>();
        for (String id : record.heldIds) {
            heldList.add(AttributeValue.fromS(id));
        }

        // sent map: keyed by sync ID → {template, signalIds, manifest, sentAt}
        // The ingest Lambda (ingest_core.plan_message) reads SENT_TEMPLATE, SENT_SIGNAL_IDS,
        // SENT_MANIFEST from these entries. Exact field names must match lks_items.py.
        Map<String, AttributeValue> sentMap = new LinkedHashMap<>();
        for (Map.Entry<String, StateTemplateSync.SentEntry> e : record.sent.entrySet()) {
            StateTemplateSync.SentEntry se = e.getValue();
            Map<String, AttributeValue> sentEntry = new LinkedHashMap<>();
            sentEntry.put(SENT_TEMPLATE, AttributeValue.fromS(se.template));
            List<AttributeValue> sigList = new ArrayList<>();
            for (Integer sigId : se.signalIds) {
                sigList.add(AttributeValue.fromN(sigId.toString()));
            }
            sentEntry.put(SENT_SIGNAL_IDS, AttributeValue.fromL(sigList));
            sentEntry.put(SENT_MANIFEST,   AttributeValue.fromS(se.manifest));
            sentEntry.put(SENT_AT,         AttributeValue.fromN(Long.toString(se.sentAt)));
            sentMap.put(e.getKey(), AttributeValue.fromM(sentEntry));
        }

        // Build UpdateExpression: SET for all present fields, REMOVE for absent optionals.
        // ExpressionAttributeNames used for every attribute (ttl, name are DynamoDB reserved words).
        Map<String, String> names = new LinkedHashMap<>();
        Map<String, AttributeValue> vals  = new LinkedHashMap<>();
        List<String> setParts    = new ArrayList<>();
        List<String> removeParts = new ArrayList<>();

        // Mandatory fields — always SET
        names.put("#lv",  F_LAST_VERSION);     vals.put(":lv",  AttributeValue.fromN(Long.toString(record.lastVersion)));
        names.put("#lsa", F_LAST_SENT_AT);     vals.put(":lsa", AttributeValue.fromN(Long.toString(record.lastSentAt)));
        names.put("#hi",  F_HELD_IDS);         vals.put(":hi",  AttributeValue.fromL(heldList));
        names.put("#hs",  F_HELD_SINCE);       vals.put(":hs",  AttributeValue.fromN(Long.toString(record.heldSince)));
        names.put("#ucs", UNCONFIRMED_SENDS);  vals.put(":ucs", AttributeValue.fromN(Integer.toString(record.unconfirmedSends)));
        names.put("#st",  F_SENT);             vals.put(":st",  AttributeValue.fromM(sentMap));
        names.put("#lca", F_LAST_CHECKIN_AT);  vals.put(":lca", AttributeValue.fromN(Long.toString(lastCheckinAt)));
        names.put("#ttl", F_TTL);              vals.put(":ttl", AttributeValue.fromN(Long.toString(ttl)));

        setParts.add("#lv = :lv");
        setParts.add("#lsa = :lsa");
        setParts.add("#hi = :hi");
        setParts.add("#hs = :hs");
        setParts.add("#ucs = :ucs");
        setParts.add("#st = :st");
        setParts.add("#lca = :lca");
        setParts.add("#ttl = :ttl");

        // Optional: lastSentManifest — SET when present, REMOVE when absent so stale value cannot survive
        names.put("#lsm", F_LAST_SENT_MANIFEST);
        if (record.lastSentManifest != null) {
            vals.put(":lsm", AttributeValue.fromS(record.lastSentManifest));
            setParts.add("#lsm = :lsm");
        } else {
            removeParts.add("#lsm");
        }

        StringBuilder expr = new StringBuilder("SET ").append(String.join(", ", setParts));
        if (!removeParts.isEmpty()) {
            expr.append(" REMOVE ").append(String.join(", ", removeParts));
        }

        ddb.updateItem(UpdateItemRequest.builder()
                .tableName(vehicleStateTable)
                .key(Map.of(
                        STATE_PK, AttributeValue.fromS(vin),
                        STATE_SK, AttributeValue.fromS(SYNC_SK)))
                .updateExpression(expr.toString())
                .expressionAttributeNames(names)
                .expressionAttributeValues(vals)
                .build());
    }

    // ── writeStatus ───────────────────────────────────────────────────────────

    /**
     * Writes the {@code TEMPLATE#{name}} status item for {@code vin} to the
     * vehicle-state table.
     *
     * <p>Writes only the {@code TEMPLATE#} sort-key prefix; never writes
     * {@code SESSION#} or {@code SIGNAL#} items (spec § D6 "One writer per item kind").
     *
     * <p>TTL is set to {@code now/1000 + }{@link #ITEM_TTL_SECONDS} (30 days).
     *
     * <p>Writes {@code strategy} in the ASSIGN row's shape:
     * {@code {"periodic": {"periodMs": N}}} for periodic templates, or
     * {@code {"onChange": {}}} for on-change templates, matching
     * {@link #F_STRATEGY}/{@link #F_DEFAULT_STRATEGY} shapes in
     * {@code services/_shared/lks_items.py}.
     * For {@code NOT_SENT} status items the {@code strategy} attribute is REMOVED
     * so stale values cannot survive an unassign.
     *
     * @param vin           car's thing name
     * @param name          template name (sort key will be {@code TEMPLATE#{name}})
     * @param syncId        sync ID sent to this car for this template
     * @param periodMs      period of the template's collection strategy in ms (null = onChange);
     *                      ignored for NOT_SENT status (strategy is REMOVEd)
     * @param result        status result from {@link StateTemplateStatus#derive}
     * @param lastCheckinAt epoch-ms of the most-recent check-in
     * @param now           current epoch-ms
     */
    public void writeStatus(String vin,
                            String name,
                            String syncId,
                            Long periodMs,
                            StateTemplateStatus.Result result,
                            long lastCheckinAt,
                            long now) {
        long ttl = now / 1000L + ITEM_TTL_SECONDS;
        String sk = STATUS_SK_PREFIX + name;

        // Build UpdateExpression: SET for all present fields, REMOVE for absent optionals.
        // ExpressionAttributeNames used for every attribute (ttl, name are DynamoDB reserved words).
        Map<String, String> names = new LinkedHashMap<>();
        Map<String, AttributeValue> vals  = new LinkedHashMap<>();
        List<String> setParts    = new ArrayList<>();
        List<String> removeParts = new ArrayList<>();

        // Mandatory fields — always SET
        names.put("#sid", F_SYNC_ID);         vals.put(":sid", AttributeValue.fromS(syncId));
        names.put("#ss",  F_SYNC_STATUS);     vals.put(":ss",  AttributeValue.fromS(result.state.status.name()));
        names.put("#lca", F_LAST_CHECKIN_AT); vals.put(":lca", AttributeValue.fromN(Long.toString(lastCheckinAt)));
        names.put("#ttl", F_TTL);             vals.put(":ttl", AttributeValue.fromN(Long.toString(ttl)));

        setParts.add("#sid = :sid");
        setParts.add("#ss = :ss");
        setParts.add("#lca = :lca");
        setParts.add("#ttl = :ttl");

        // Optional: carSyncId — SET when present, REMOVE when absent
        names.put("#csi", F_CAR_SYNC_ID);
        if (result.state.carSyncId != null) {
            vals.put(":csi", AttributeValue.fromS(result.state.carSyncId));
            setParts.add("#csi = :csi");
        } else {
            removeParts.add("#csi");
        }

        // Optional: carSyncSince — SET when > 0, REMOVE otherwise
        names.put("#css", F_CAR_SYNC_SINCE);
        if (result.state.carSyncSince > 0) {
            vals.put(":css", AttributeValue.fromN(Long.toString(result.state.carSyncSince)));
            setParts.add("#css = :css");
        } else {
            removeParts.add("#css");
        }

        // Optional: syncReason — SET when present, REMOVE when absent
        names.put("#sr",  F_SYNC_REASON);
        if (result.state.syncReason != null) {
            vals.put(":sr",  AttributeValue.fromS(result.state.syncReason));
            setParts.add("#sr = :sr");
        } else {
            removeParts.add("#sr");
        }

        // Optional: undecodableSignals — SET when non-empty, REMOVE when empty
        names.put("#uds", F_UNDECODABLE_SIGNALS);
        if (!result.undecodableSignals.isEmpty()) {
            List<AttributeValue> undecodList = new ArrayList<>();
            for (Integer sigId : result.undecodableSignals) {
                undecodList.add(AttributeValue.fromN(sigId.toString()));
            }
            vals.put(":uds", AttributeValue.fromL(undecodList));
            setParts.add("#uds = :uds");
        } else {
            removeParts.add("#uds");
        }

        // Optional: strategy — SET in ASSIGN row shape when not NOT_SENT; REMOVE when NOT_SENT.
        // Shape: {"periodic": {"periodMs": N}} or {"onChange": {}}.
        // NOT_SENT rows have no collection strategy (the template is not on the car).
        names.put("#strat", F_STRATEGY);
        if (result.state.status != CheckinReconciler.Status.NOT_SENT) {
            Map<String, AttributeValue> stratMap = new LinkedHashMap<>();
            if (periodMs != null) {
                Map<String, AttributeValue> periodic = new LinkedHashMap<>();
                periodic.put("periodMs", AttributeValue.fromN(periodMs.toString()));
                stratMap.put("periodic", AttributeValue.fromM(periodic));
            } else {
                stratMap.put("onChange", AttributeValue.fromM(Collections.emptyMap()));
            }
            vals.put(":strat", AttributeValue.fromM(stratMap));
            setParts.add("#strat = :strat");
        } else {
            removeParts.add("#strat");
        }

        StringBuilder expr = new StringBuilder("SET ").append(String.join(", ", setParts));
        if (!removeParts.isEmpty()) {
            expr.append(" REMOVE ").append(String.join(", ", removeParts));
        }

        ddb.updateItem(UpdateItemRequest.builder()
                .tableName(vehicleStateTable)
                .key(Map.of(
                        STATE_PK, AttributeValue.fromS(vin),
                        STATE_SK, AttributeValue.fromS(sk)))
                .updateExpression(expr.toString())
                .expressionAttributeNames(names)
                .expressionAttributeValues(vals)
                .build());
    }

    // ── StatusReadResult ─────────────────────────────────────────────────────

    /**
     * Result of {@link #readStatus}: the persisted {@link CheckinReconciler.CarState}
     * and the stored {@link #F_SYNC_ID} for the template.
     *
     * <p>Having the item's own {@code syncId} available without searching the SYNC sent
     * map matches stage 1's restart-seed rule (spec § D7 reconcileCheckin/:1202-1207).
     * The sent map can hold multiple IDs for the same template name after an edit, and
     * DynamoDB map iteration order is undefined, so the lookup can pick the stale ID.
     * The status item's {@code syncId} is always the most-recently sent one.
     */
    public static final class StatusReadResult {
        /** The persisted car state. */
        public final CheckinReconciler.CarState state;
        /** The stored sync ID sent to this car for this template (may be null). */
        public final String syncId;

        public StatusReadResult(CheckinReconciler.CarState state, String syncId) {
            this.state  = state;
            this.syncId = syncId;
        }
    }

    // ── readStatus ────────────────────────────────────────────────────────────

    /**
     * Reads the {@code TEMPLATE#{name}} status item for {@code vin} from the
     * vehicle-state table.
     *
     * <p>Used for restart seeding: on first observation of a (VIN, template name),
     * the processor seeds the previous {@link CheckinReconciler.CarState} from DynamoDB
     * so that {@code carSyncSince} and the MISSING counter survive a Flink restart.
     * The returned {@link StatusReadResult#syncId} is the item's own stored sync ID,
     * used to decide whether to seed the check-in counter at 3.
     *
     * @param vin  car's thing name
     * @param name template name (sort key will be {@code TEMPLATE#{name}})
     * @return {@link StatusReadResult} with the persisted state and syncId, or {@code null}
     *         when the item is absent or its {@code syncStatus} is unparsable
     */
    public StatusReadResult readStatus(String vin, String name) {
        GetItemResponse resp = ddb.getItem(GetItemRequest.builder()
                .tableName(vehicleStateTable)
                .key(Map.of(
                        STATE_PK, AttributeValue.fromS(vin),
                        STATE_SK, AttributeValue.fromS(STATUS_SK_PREFIX + name)))
                .consistentRead(true)
                .build());

        Map<String, AttributeValue> item = resp.item();
        if (item == null || item.isEmpty()) {
            return null;
        }
        try {
            String statusStr = s(item, F_SYNC_STATUS);
            if (statusStr == null) return null;
            CheckinReconciler.Status status = CheckinReconciler.Status.valueOf(statusStr);
            String carSyncId   = s(item, F_CAR_SYNC_ID);
            long carSyncSince  = ln(item, F_CAR_SYNC_SINCE);
            String syncReason  = s(item, F_SYNC_REASON);
            String syncId      = s(item, F_SYNC_ID);    // A-W1: return the item's own syncId
            return new StatusReadResult(
                    new CheckinReconciler.CarState(status, carSyncId, carSyncSince, syncReason),
                    syncId);
        } catch (IllegalArgumentException e) {
            // Unparsable syncStatus enum value — treat as absent
            return null;
        }
    }

    // ── Internal: built-ins scan ──────────────────────────────────────────────

    /**
     * Scans the state-templates table for DEF rows with {@code autoDeploy=true}.
     *
     * <p>Built-ins are FWE-deployed to every car, so they appear in the desired
     * set regardless of per-car assignments.  Uses pagination to handle large tables.
     */
    private List<StateTemplateSync.Desired> scanBuiltIns() {
        List<StateTemplateSync.Desired> result = new ArrayList<>();

        ScanRequest.Builder scanBuilder = ScanRequest.builder()
                .tableName(templatesTable)
                .filterExpression("#bi = :t AND #ad = :t AND #sk = :def")
                .expressionAttributeNames(Map.of(
                        "#bi", F_BUILT_IN,
                        "#ad", F_AUTO_DEPLOY,
                        "#sk", TEMPLATES_SK))
                .expressionAttributeValues(Map.of(
                        ":t",   AttributeValue.fromBool(true),
                        ":def", AttributeValue.fromS(DEF_SK)));

        Map<String, AttributeValue> lastKey = null;
        do {
            ScanRequest req = lastKey == null
                    ? scanBuilder.build()
                    : scanBuilder.exclusiveStartKey(lastKey).build();
            ScanResponse resp = ddb.scan(req);
            for (Map<String, AttributeValue> item : resp.items()) {
                StateTemplateSync.Desired d = defRowToDesired(item, true);
                if (d != null) {
                    result.add(d);
                }
            }
            lastKey = resp.hasLastEvaluatedKey() ? resp.lastEvaluatedKey() : null;
        } while (lastKey != null);

        return Collections.unmodifiableList(result);
    }

    // ── Internal: assignment query ────────────────────────────────────────────

    /**
     * Queries the {@code vin-index} GSI for all ASSIGN rows belonging to {@code vin},
     * then fetches each template's DEF row to obtain signal IDs.
     *
     * <p>An ASSIGN row whose corresponding DEF is absent is silently skipped
     * (the template was deleted after the assignment was created).
     */
    private List<StateTemplateSync.Desired> queryAssignments(String vin) {
        List<StateTemplateSync.Desired> result = new ArrayList<>();

        QueryRequest.Builder qb = QueryRequest.builder()
                .tableName(templatesTable)
                .indexName(VIN_INDEX)
                .keyConditionExpression("#v = :vin")
                .expressionAttributeNames(Map.of("#v", F_VIN))
                .expressionAttributeValues(Map.of(":vin", AttributeValue.fromS(vin)));

        Map<String, AttributeValue> lastKey = null;
        do {
            QueryRequest req = lastKey == null
                    ? qb.build()
                    : qb.exclusiveStartKey(lastKey).build();
            QueryResponse resp = ddb.query(req);
            for (Map<String, AttributeValue> assignRow : resp.items()) {
                StateTemplateSync.Desired d = assignRowToDesired(assignRow);
                if (d != null) {
                    result.add(d);
                }
            }
            lastKey = resp.hasLastEvaluatedKey() ? resp.lastEvaluatedKey() : null;
        } while (lastKey != null);

        return Collections.unmodifiableList(result);
    }

    /**
     * Converts an ASSIGN row to a {@link StateTemplateSync.Desired} by looking up the DEF.
     *
     * <p>Returns {@code null} when the DEF is absent (ASSIGN without DEF is skipped).
     */
    private StateTemplateSync.Desired assignRowToDesired(Map<String, AttributeValue> assignRow) {
        // Extract template name from the ASSIGN row's pk (TEMPLATE#{name})
        AttributeValue pkAv = assignRow.get(TEMPLATES_PK);
        if (pkAv == null || pkAv.s() == null) return null;
        String pk = pkAv.s();
        if (!pk.startsWith(TEMPLATE_PK_PREFIX)) return null;
        String templateName = pk.substring(TEMPLATE_PK_PREFIX.length());

        // Fetch the DEF row for signals
        GetItemResponse defResp = ddb.getItem(GetItemRequest.builder()
                .tableName(templatesTable)
                .key(Map.of(
                        TEMPLATES_PK, AttributeValue.fromS(pk),
                        TEMPLATES_SK, AttributeValue.fromS(DEF_SK)))
                .build());
        Map<String, AttributeValue> defItem = defResp.item();
        if (defItem == null || defItem.isEmpty()) {
            // DEF gone — skip this assignment
            return null;
        }

        List<Integer> signalIds = parseSignalIds(defItem.get(F_SIGNAL_IDS));
        Long periodMs           = parsePeriodMs(assignRow.get(F_STRATEGY));
        long assignedAt         = parseAssignedAt(assignRow.get(F_ASSIGNED_AT));

        return new StateTemplateSync.Desired(templateName, signalIds, periodMs, false, assignedAt);
    }

    /**
     * Converts a DEF row to a {@link StateTemplateSync.Desired} using its
     * {@link #F_DEFAULT_STRATEGY}.
     *
     * @param builtIn whether the template is a built-in ({@code builtIn=true})
     * @return desired template, or {@code null} if the row is malformed
     */
    private static StateTemplateSync.Desired defRowToDesired(Map<String, AttributeValue> item,
                                                              boolean builtIn) {
        AttributeValue nameAv = item.get(F_NAME);
        if (nameAv == null || nameAv.s() == null) return null;
        String name = nameAv.s();

        List<Integer> signalIds = parseSignalIds(item.get(F_SIGNAL_IDS));
        Long periodMs           = parsePeriodMs(item.get(F_DEFAULT_STRATEGY));

        return new StateTemplateSync.Desired(name, signalIds, periodMs, builtIn, 0L);
    }

    // ── Internal: SYNC item deserialisation ───────────────────────────────────

    private static StateTemplateSync.SyncRecord parseSyncItem(Map<String, AttributeValue> item) {
        long lastVersion       = ln(item, F_LAST_VERSION);
        long lastSentAt        = ln(item, F_LAST_SENT_AT);
        String lastSentManifest = s(item, F_LAST_SENT_MANIFEST);

        // heldIds stored as L of S
        Set<String> heldIds = new HashSet<>();
        AttributeValue heldAv = item.get(F_HELD_IDS);
        if (heldAv != null && heldAv.l() != null) {
            for (AttributeValue av : heldAv.l()) {
                if (av.s() != null) heldIds.add(av.s());
            }
        }

        long heldSince        = ln(item, F_HELD_SINCE);
        int  unconfirmedSends = (int) ln(item, UNCONFIRMED_SENDS);

        Map<String, StateTemplateSync.SentEntry> sent = parseSentMap(item.get(F_SENT));

        return new StateTemplateSync.SyncRecord(
                lastVersion, lastSentAt, lastSentManifest,
                heldIds, heldSince, unconfirmedSends, sent);
    }

    private static Map<String, StateTemplateSync.SentEntry> parseSentMap(AttributeValue sentAv) {
        if (sentAv == null || sentAv.m() == null) return Collections.emptyMap();
        Map<String, StateTemplateSync.SentEntry> result = new LinkedHashMap<>();
        for (Map.Entry<String, AttributeValue> e : sentAv.m().entrySet()) {
            String syncId = e.getKey();
            Map<String, AttributeValue> m = e.getValue().m();
            if (m == null) continue;

            String templateName = s(m, SENT_TEMPLATE);
            if (templateName == null) continue;
            List<Integer> signalIds = parseSignalIds(m.get(SENT_SIGNAL_IDS));
            String manifest         = s(m, SENT_MANIFEST);
            if (manifest == null) manifest = "";
            long sentAt             = ln(m, SENT_AT);

            result.put(syncId, new StateTemplateSync.SentEntry(templateName, signalIds, manifest, sentAt));
        }
        return result;
    }

    // ── Internal: type/attribute helpers ─────────────────────────────────────

    /**
     * Parses signal IDs from a DynamoDB L (list of N numbers).
     * DynamoDB stores them as strings via N type; this method converts each to int.
     */
    private static List<Integer> parseSignalIds(AttributeValue av) {
        if (av == null || av.l() == null) return Collections.emptyList();
        List<Integer> result = new ArrayList<>();
        for (AttributeValue elem : av.l()) {
            if (elem.n() != null) {
                try {
                    result.add(Integer.parseInt(elem.n()));
                } catch (NumberFormatException ignored) {
                    // Skip malformed entries
                }
            }
        }
        return result;
    }

    /**
     * Parses {@code periodMs} from a strategy attribute map.
     *
     * <p>Returns {@code null} for an on-change strategy (no {@code periodic} key).
     * Returns the period in ms for a periodic strategy.
     * Shape stored by Python: {@code {"periodic": {"periodMs": N}}} or {@code {"onChange": {}}}.
     */
    private static Long parsePeriodMs(AttributeValue stratAv) {
        if (stratAv == null || stratAv.m() == null) return null;
        Map<String, AttributeValue> strat = stratAv.m();
        AttributeValue periodicAv = strat.get("periodic");
        if (periodicAv == null || periodicAv.m() == null) return null;
        AttributeValue pmAv = periodicAv.m().get("periodMs");
        if (pmAv == null || pmAv.n() == null) return null;
        try {
            return Long.parseLong(pmAv.n());
        } catch (NumberFormatException e) {
            return null;
        }
    }

    /**
     * Parses an ISO-8601 {@code assignedAt} string from an ASSIGN row to epoch-ms.
     *
     * <p>Python stores ISO-8601 via {@code datetime.now(timezone.utc).isoformat()},
     * e.g. {@code "2024-01-01T10:30:00+00:00"}. Falls back to {@code 0L} on parse failure.
     */
    private static long parseAssignedAt(AttributeValue av) {
        if (av == null || av.s() == null) return 0L;
        try {
            return OffsetDateTime.parse(av.s()).toInstant().toEpochMilli();
        } catch (DateTimeParseException e) {
            return 0L;
        }
    }

    private static String s(Map<String, AttributeValue> m, String attr) {
        AttributeValue av = m.get(attr);
        return (av != null && av.s() != null) ? av.s() : null;
    }

    private static long ln(Map<String, AttributeValue> m, String attr) {
        AttributeValue av = m.get(attr);
        if (av == null || av.n() == null) return 0L;
        try {
            return Long.parseLong(av.n());
        } catch (NumberFormatException e) {
            return 0L;
        }
    }

    // ── Internal: cache record ────────────────────────────────────────────────

    private static final class CachedAssignments {
        final List<StateTemplateSync.Desired> desired;
        final long cachedAt;

        CachedAssignments(List<StateTemplateSync.Desired> desired, long cachedAt) {
            this.desired  = desired;
            this.cachedAt = cachedAt;
        }
    }
}
