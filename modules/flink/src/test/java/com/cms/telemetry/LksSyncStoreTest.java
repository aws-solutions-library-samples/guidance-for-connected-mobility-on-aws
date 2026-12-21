// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
/*
 * Tests for LksSyncStore.
 *
 * Uses a FakeDynamo (implements DynamoDbClient) that records every call and
 * returns seeded items — consistent with the DynamoSyncStatusSinkTest pattern.
 *
 * Covers (spec T3.2a Accept):
 *   - desiredFor: built-ins loaded from scan; ASSIGN rows add per-car entries
 *   - desiredFor: ASSIGN without DEF is skipped
 *   - desiredFor: 60 s cache honoured (fake counts calls)
 *   - readSync/writeSync: round-trip of SyncRecord; all fields preserved
 *   - writeSync: sent-entry keys match lks_items.py constants (SENT_TEMPLATE, etc.)
 *   - writeStatus: sk always starts with TEMPLATE# (not SESSION# or SIGNAL#)
 *   - parity test: reads lks_items.py and checks every Java constant
 *
 * Mutants caught by name in comments on the failing test:
 *   M1 — sent entry SENT_TEMPLATE renamed:   testWriteSync_sentEntryHasSentTemplateKey
 *   M2 — ASSIGN without DEF not skipped:     testDesiredFor_assignWithoutDefSkipped
 *   M3 — cache ignored (scan on every call): testDesiredFor_builtInCacheHonored
 *   M4 — write to SESSION#/SIGNAL# key:      testWriteStatus_skMustBeTEMPLATEPrefix
 */
package com.cms.telemetry;

import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.io.File;
import java.lang.reflect.Field;
import java.lang.reflect.Modifier;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.*;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import static org.junit.Assert.*;

public class LksSyncStoreTest {

    // ═════════════════════════════════════════════════════════════════════════
    // FakeDynamo
    // ═════════════════════════════════════════════════════════════════════════

    /**
     * Minimal in-memory DynamoDB double that handles GetItem, PutItem, Scan, and
     * Query (vin-index only).  Counts Scan and Query calls so cache tests can
     * assert that the store does not re-query within the 60 s window.
     */
    static class FakeDynamo implements DynamoDbClient {

        /** Items per table: tableName → {itemKey → item}. */
        private final Map<String, Map<String, Map<String, AttributeValue>>> tables
                = new LinkedHashMap<>();

        /** All UpdateItem resulting items in call order (snapshot after each update). */
        final List<Map<String, AttributeValue>> updateItems = new ArrayList<>();
        /** Number of Scan calls received. */
        int scanCount = 0;
        /** Number of Query calls received (vin-index). */
        int queryCount = 0;

        // ── Seed helpers ──────────────────────────────────────────────────────

        /** Seed an item whose partition key is {@code "pk"} (state-templates table). */
        void seedPk(String tableName,
                    String pk, String sk,
                    Map<String, AttributeValue> extra) {
            Map<String, AttributeValue> item = new LinkedHashMap<>();
            item.put("pk", AttributeValue.fromS(pk));
            item.put("sk", AttributeValue.fromS(sk));
            item.putAll(extra);
            tables.computeIfAbsent(tableName, t -> new LinkedHashMap<>())
                  .put(pk + "\u0000" + sk, item);
        }

        /** Seed an item whose partition key is {@code "vin"} (vehicle-state table). */
        void seedVin(String tableName,
                     String vin, String sk,
                     Map<String, AttributeValue> extra) {
            Map<String, AttributeValue> item = new LinkedHashMap<>();
            item.put("vin", AttributeValue.fromS(vin));
            item.put("sk",  AttributeValue.fromS(sk));
            item.putAll(extra);
            tables.computeIfAbsent(tableName, t -> new LinkedHashMap<>())
                  .put(vin + "\u0000" + sk, item);
        }

        // ── DynamoDbClient interface ───────────────────────────────────────────

        @Override
        public GetItemResponse getItem(GetItemRequest req) {
            Map<String, AttributeValue> key = req.key();
            String pk;
            if (key.containsKey("pk")) {
                pk = key.get("pk").s();
            } else {
                pk = key.get("vin").s();  // vehicle-state table
            }
            String sk   = key.get("sk").s();
            String tableKey = pk + "\u0000" + sk;

            Map<String, Map<String, AttributeValue>> table =
                    tables.getOrDefault(req.tableName(), Collections.emptyMap());
            Map<String, AttributeValue> item = table.get(tableKey);
            if (item == null) {
                return GetItemResponse.builder().build();
            }
            return GetItemResponse.builder().item(item).build();
        }

        @Override
        public PutItemResponse putItem(PutItemRequest req) {
            throw new UnsupportedOperationException(
                    "putItem is forbidden: Flink role has only GetItem/UpdateItem on lks-vehicle-state");
        }

        @Override
        public UpdateItemResponse updateItem(UpdateItemRequest req) {
            Map<String, AttributeValue> key = req.key();
            String pkVal = key.containsKey("pk") ? key.get("pk").s() : key.get("vin").s();
            String skVal = key.get("sk").s();
            String tableKey = pkVal + "\u0000" + skVal;

            Map<String, String> nameMap = req.expressionAttributeNames() != null
                    ? req.expressionAttributeNames() : Collections.emptyMap();
            Map<String, AttributeValue> valMap = req.expressionAttributeValues() != null
                    ? req.expressionAttributeValues() : Collections.emptyMap();

            // Get or create item in table
            Map<String, Map<String, AttributeValue>> tableMap =
                    tables.computeIfAbsent(req.tableName(), t -> new LinkedHashMap<>());
            Map<String, AttributeValue> item =
                    tableMap.computeIfAbsent(tableKey, k -> new LinkedHashMap<>());

            // Stamp key attributes
            if (key.containsKey("pk")) {
                item.put("pk",  key.get("pk"));
            } else {
                item.put("vin", key.get("vin"));
            }
            item.put("sk", key.get("sk"));

            // Parse and apply UpdateExpression (supports SET … REMOVE … sections)
            String updExpr = req.updateExpression();
            int removeIdx  = updExpr.indexOf(" REMOVE ");
            String setSection    = (removeIdx >= 0 ? updExpr.substring(0, removeIdx) : updExpr).trim();
            String removeSection = (removeIdx >= 0 ? updExpr.substring(removeIdx + 8) : "").trim();

            if (setSection.startsWith("SET ")) setSection = setSection.substring(4).trim();

            // Apply SET assignments: "#alias = :alias, ..."
            if (!setSection.isEmpty()) {
                for (String part : setSection.split(",\\s*")) {
                    part = part.trim();
                    int eqIdx = part.indexOf('=');
                    if (eqIdx < 0) continue;
                    String nameAlias = part.substring(0, eqIdx).trim();
                    String valAlias  = part.substring(eqIdx + 1).trim();
                    String attrName  = nameAlias.startsWith("#")
                            ? nameMap.getOrDefault(nameAlias, nameAlias.substring(1)) : nameAlias;
                    AttributeValue attrVal = valAlias.startsWith(":") ? valMap.get(valAlias) : null;
                    if (attrVal != null) item.put(attrName, attrVal);
                }
            }

            // Apply REMOVE attributes: "#alias, ..."
            if (!removeSection.isEmpty()) {
                for (String part : removeSection.split(",\\s*")) {
                    part = part.trim();
                    if (part.isEmpty()) continue;
                    String attrName = part.startsWith("#")
                            ? nameMap.getOrDefault(part, part.substring(1)) : part;
                    item.remove(attrName);
                }
            }

            // Record a snapshot of the item after this update
            updateItems.add(new LinkedHashMap<>(item));
            return UpdateItemResponse.builder().build();
        }

        @Override
        public ScanResponse scan(ScanRequest req) {
            scanCount++;
            List<Map<String, AttributeValue>> items = new ArrayList<>();
            Map<String, Map<String, AttributeValue>> table =
                    tables.getOrDefault(req.tableName(), Collections.emptyMap());
            // Return all DEF rows that have autoDeploy=true (no FilterExpression evaluation)
            for (Map<String, AttributeValue> item : table.values()) {
                AttributeValue skAv = item.get("sk");
                AttributeValue adAv = item.get("autoDeploy");
                if (skAv != null && "DEF".equals(skAv.s())
                        && adAv != null && Boolean.TRUE.equals(adAv.bool())) {
                    items.add(item);
                }
            }
            return ScanResponse.builder().items(items).build();
        }

        @Override
        public QueryResponse query(QueryRequest req) {
            queryCount++;
            // Extract VIN from EAV ":vin"
            String vin = null;
            if (req.expressionAttributeValues() != null) {
                AttributeValue vinAv = req.expressionAttributeValues().get(":vin");
                if (vinAv != null && vinAv.s() != null) {
                    vin = vinAv.s();
                }
            }
            List<Map<String, AttributeValue>> items = new ArrayList<>();
            if (vin != null) {
                Map<String, Map<String, AttributeValue>> table =
                        tables.getOrDefault(req.tableName(), Collections.emptyMap());
                for (Map<String, AttributeValue> item : table.values()) {
                    AttributeValue vinAv = item.get("vin");
                    AttributeValue skAv  = item.get("sk");
                    if (vinAv != null && vin.equals(vinAv.s())
                            && skAv != null && skAv.s() != null
                            && skAv.s().startsWith("ASSIGN#")) {
                        items.add(item);
                    }
                }
            }
            return QueryResponse.builder().items(items).build();
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    // ═════════════════════════════════════════════════════════════════════════
    // Test constants
    // ═════════════════════════════════════════════════════════════════════════

    private static final String TMPL_TABLE  = "cms-test-state-templates";
    private static final String STATE_TABLE = "cms-test-lks-vehicle-state";
    private static final long   NOW         = 1_700_000_000_000L;   // arbitrary epoch ms

    // ── Helpers for building seed items ──────────────────────────────────────

    private static Map<String, AttributeValue> defItem(String name,
                                                        List<Integer> signalIds,
                                                        boolean builtIn,
                                                        boolean autoDeploy,
                                                        Long periodMs) {
        Map<String, AttributeValue> m = new LinkedHashMap<>();
        m.put("name",        AttributeValue.fromS(name));
        List<AttributeValue> sigs = new ArrayList<>();
        for (Integer id : signalIds) sigs.add(AttributeValue.fromN(id.toString()));
        m.put("signalIds",   AttributeValue.fromL(sigs));
        m.put("builtIn",     AttributeValue.fromBool(builtIn));
        m.put("autoDeploy",  AttributeValue.fromBool(autoDeploy));
        Map<String, AttributeValue> strat = new LinkedHashMap<>();
        if (periodMs != null) {
            Map<String, AttributeValue> per = new LinkedHashMap<>();
            per.put("periodMs", AttributeValue.fromN(periodMs.toString()));
            strat.put("periodic", AttributeValue.fromM(per));
        } else {
            strat.put("onChange", AttributeValue.fromM(Collections.emptyMap()));
        }
        m.put("defaultStrategy", AttributeValue.fromM(strat));
        return m;
    }

    private static Map<String, AttributeValue> assignItem(String name,
                                                           String vehicleId,
                                                           String vin,
                                                           Long periodMs,
                                                           String assignedAt) {
        Map<String, AttributeValue> m = new LinkedHashMap<>();
        // pk/sk are added by seedPk
        m.put("vehicleId",  AttributeValue.fromS(vehicleId));
        m.put("vin",        AttributeValue.fromS(vin));
        Map<String, AttributeValue> strat = new LinkedHashMap<>();
        if (periodMs != null) {
            Map<String, AttributeValue> per = new LinkedHashMap<>();
            per.put("periodMs", AttributeValue.fromN(periodMs.toString()));
            strat.put("periodic", AttributeValue.fromM(per));
        } else {
            strat.put("onChange", AttributeValue.fromM(Collections.emptyMap()));
        }
        m.put("strategy",   AttributeValue.fromM(strat));
        m.put("assignedAt", AttributeValue.fromS(assignedAt));
        return m;
    }

    private static StateTemplateSync.SyncRecord emptySync(long version, long sentAt,
                                                           String manifest) {
        return new StateTemplateSync.SyncRecord(
                version, sentAt, manifest,
                Collections.emptySet(), 0L, 0,
                Collections.emptyMap());
    }

    private static StateTemplateSync.SentEntry sentEntry(String template,
                                                          List<Integer> sigs,
                                                          String manifest,
                                                          long sentAt) {
        return new StateTemplateSync.SentEntry(template, sigs, manifest, sentAt);
    }

    private static StateTemplateStatus.Result statusResult(
            CheckinReconciler.Status status,
            String carSyncId,
            long carSyncSince,
            String reason,
            List<Integer> undecodable) {
        CheckinReconciler.CarState state = new CheckinReconciler.CarState(
                status, carSyncId, carSyncSince, reason);
        return new StateTemplateStatus.Result(state, true, undecodable);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // desiredFor — built-ins
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void testDesiredFor_builtInScanReturnsAutoDeployDefs() {
        FakeDynamo fake = new FakeDynamo();
        // Seed two built-in DEF rows
        fake.seedPk(TMPL_TABLE, "TEMPLATE#vehicle-status", "DEF",
                defItem("vehicle-status", Arrays.asList(66, 243), true, true, 5000L));
        fake.seedPk(TMPL_TABLE, "TEMPLATE#vehicle-location", "DEF",
                defItem("vehicle-location", Arrays.asList(219, 220), true, true, 5000L));
        // Seed a non-autoDeploy DEF (should not appear in built-ins)
        fake.seedPk(TMPL_TABLE, "TEMPLATE#custom-t", "DEF",
                defItem("custom-t", Arrays.asList(1, 2), false, false, null));

        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);
        List<StateTemplateSync.Desired> desired = store.desiredFor("VIN001", NOW);

        // Both built-ins must appear
        Map<String, StateTemplateSync.Desired> byName = new LinkedHashMap<>();
        for (StateTemplateSync.Desired d : desired) byName.put(d.name, d);
        assertTrue("vehicle-status must be in desired", byName.containsKey("vehicle-status"));
        assertTrue("vehicle-location must be in desired", byName.containsKey("vehicle-location"));
        // custom-t (non-auto-deploy) must NOT appear as a built-in
        assertFalse("non-autoDeploy must not be a built-in", byName.containsKey("custom-t"));

        // Both built-ins are flagged builtIn=true with correct signals and periodMs
        StateTemplateSync.Desired vs = byName.get("vehicle-status");
        assertTrue("vehicle-status is builtIn", vs.builtIn);
        assertEquals(Long.valueOf(5000L), vs.periodMs);
        assertTrue("vehicle-status signals include 66", vs.signalIds.contains(66));
        assertTrue("vehicle-status signals include 243", vs.signalIds.contains(243));
    }

    @Test
    public void testDesiredFor_builtInCacheHonored() {
        // M3 (mutant: cache ignored) — the scan must fire only once within 60 s
        FakeDynamo fake = new FakeDynamo();
        fake.seedPk(TMPL_TABLE, "TEMPLATE#vehicle-status", "DEF",
                defItem("vehicle-status", Arrays.asList(66), true, true, 5000L));

        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);
        store.desiredFor("VIN001", NOW);
        store.desiredFor("VIN002", NOW);            // different VIN, same time
        store.desiredFor("VIN001", NOW + 1000L);    // 1 s later, within 60 s

        assertEquals("scan must fire only once within the 60 s cache window", 1, fake.scanCount);
    }

    @Test
    public void testDesiredFor_cacheExpiredTriggersRescan() {
        FakeDynamo fake = new FakeDynamo();
        fake.seedPk(TMPL_TABLE, "TEMPLATE#vehicle-status", "DEF",
                defItem("vehicle-status", Arrays.asList(66), true, true, 5000L));

        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);
        store.desiredFor("VIN001", NOW);
        // After 60 s + 1 ms the cache must be stale
        store.desiredFor("VIN001", NOW + LksSyncStore.CACHE_TTL_MS + 1);

        assertEquals("scan must re-fire after the 60 s cache expires", 2, fake.scanCount);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // desiredFor — assignments
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void testDesiredFor_assignmentIncludesSignalsFromDef() {
        FakeDynamo fake = new FakeDynamo();
        // Seed a non-builtin DEF
        fake.seedPk(TMPL_TABLE, "TEMPLATE#custom-t", "DEF",
                defItem("custom-t", Arrays.asList(100, 200), false, false, null));
        // Seed an ASSIGN row for VIN001 (onChange strategy)
        Map<String, AttributeValue> assignFields =
                assignItem("custom-t", "V1", "VIN001", null, "2024-01-01T00:00:00+00:00");
        fake.seedPk(TMPL_TABLE, "TEMPLATE#custom-t", "ASSIGN#V1", assignFields);

        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);
        List<StateTemplateSync.Desired> desired = store.desiredFor("VIN001", NOW);

        Map<String, StateTemplateSync.Desired> byName = new LinkedHashMap<>();
        for (StateTemplateSync.Desired d : desired) byName.put(d.name, d);
        assertTrue("custom-t must appear via assignment", byName.containsKey("custom-t"));

        StateTemplateSync.Desired d = byName.get("custom-t");
        assertFalse("assignment must have builtIn=false", d.builtIn);
        // Signals from DEF, strategy from ASSIGN
        assertTrue("signals from DEF must include 100", d.signalIds.contains(100));
        assertTrue("signals from DEF must include 200", d.signalIds.contains(200));
        assertNull("onChange strategy → periodMs null", d.periodMs);
    }

    @Test
    public void testDesiredFor_assignmentStrategyOverridesDefStrategy() {
        FakeDynamo fake = new FakeDynamo();
        // DEF has periodic 5000 as default, but ASSIGN gives periodic 10000
        fake.seedPk(TMPL_TABLE, "TEMPLATE#t1", "DEF",
                defItem("t1", Arrays.asList(1), false, false, 5000L));
        Map<String, AttributeValue> assignFields =
                assignItem("t1", "V2", "VIN001", 10000L, "2024-06-01T12:00:00+00:00");
        fake.seedPk(TMPL_TABLE, "TEMPLATE#t1", "ASSIGN#V2", assignFields);

        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);
        List<StateTemplateSync.Desired> desired = store.desiredFor("VIN001", NOW);

        Map<String, StateTemplateSync.Desired> byName = new LinkedHashMap<>();
        for (StateTemplateSync.Desired d : desired) byName.put(d.name, d);
        assertTrue(byName.containsKey("t1"));
        assertEquals("assignment strategy (10000) must override DEF default (5000)",
                Long.valueOf(10000L), byName.get("t1").periodMs);
    }

    @Test
    public void testDesiredFor_assignWithoutDefSkipped() {
        // M2 (mutant: ASSIGN without DEF not skipped)
        FakeDynamo fake = new FakeDynamo();
        // No DEF row for "ghost-t" — only an ASSIGN
        Map<String, AttributeValue> assignFields =
                assignItem("ghost-t", "V3", "VIN001", 5000L, "2024-01-01T00:00:00+00:00");
        fake.seedPk(TMPL_TABLE, "TEMPLATE#ghost-t", "ASSIGN#V3", assignFields);

        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);
        List<StateTemplateSync.Desired> desired = store.desiredFor("VIN001", NOW);

        Map<String, StateTemplateSync.Desired> byName = new LinkedHashMap<>();
        for (StateTemplateSync.Desired d : desired) byName.put(d.name, d);
        assertFalse("ASSIGN whose DEF is gone must be skipped", byName.containsKey("ghost-t"));
    }

    @Test
    public void testDesiredFor_assignmentCacheHonored() {
        FakeDynamo fake = new FakeDynamo();
        fake.seedPk(TMPL_TABLE, "TEMPLATE#t2", "DEF",
                defItem("t2", Arrays.asList(5), false, false, 5000L));
        fake.seedPk(TMPL_TABLE, "TEMPLATE#t2", "ASSIGN#VA",
                assignItem("t2", "VA", "VIN002", 5000L, "2024-01-01T00:00:00+00:00"));

        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);
        store.desiredFor("VIN002", NOW);
        store.desiredFor("VIN002", NOW + 1000L);  // within 60 s

        assertEquals("vin-index query must fire only once per VIN within 60 s", 1, fake.queryCount);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // readSync
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void testReadSync_absentReturnsNull() {
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);
        assertNull("absent SYNC item must return null", store.readSync("VIN_ABSENT"));
    }

    @Test
    public void testReadSync_roundTrip() {
        // Write a SyncRecord via writeSync, then read it back via readSync.
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        Map<String, StateTemplateSync.SentEntry> sent = new LinkedHashMap<>();
        sent.put("lks:t1@abc",
                sentEntry("t1", Arrays.asList(10, 20), "manifest-v1", NOW - 1000L));
        sent.put("lks:t2@def",
                sentEntry("t2", Arrays.asList(30), "manifest-v1", NOW - 2000L));

        StateTemplateSync.SyncRecord record = new StateTemplateSync.SyncRecord(
                42L, NOW - 500L, "manifest-v1",
                new HashSet<>(Arrays.asList("lks:t1@abc")),
                NOW - 10_000L, 1, sent);

        store.writeSync("VIN001", record, NOW - 100L, NOW);

        StateTemplateSync.SyncRecord read = store.readSync("VIN001");
        assertNotNull("readSync must return the written record", read);

        assertEquals("lastVersion", 42L, read.lastVersion);
        assertEquals("lastSentAt", NOW - 500L, read.lastSentAt);
        assertEquals("lastSentManifest", "manifest-v1", read.lastSentManifest);
        assertEquals("heldIds", Collections.singleton("lks:t1@abc"), read.heldIds);
        assertEquals("heldSince", NOW - 10_000L, read.heldSince);
        assertEquals("unconfirmedSends", 1, read.unconfirmedSends);

        // sent map round-trip
        assertEquals("sent map size", 2, read.sent.size());
        StateTemplateSync.SentEntry se = read.sent.get("lks:t1@abc");
        assertNotNull("lks:t1@abc must be in sent map", se);
        assertEquals("sent entry template", "t1", se.template);
        assertEquals("sent entry manifest", "manifest-v1", se.manifest);
        assertEquals("sent entry sentAt", NOW - 1000L, se.sentAt);
        assertEquals("sent entry signalIds", Arrays.asList(10, 20), se.signalIds);
    }

    @Test
    public void testReadSync_emptyHeldIds() {
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        StateTemplateSync.SyncRecord record = emptySync(0L, 0L, null);
        store.writeSync("VIN002", record, 0L, NOW);

        StateTemplateSync.SyncRecord read = store.readSync("VIN002");
        assertNotNull(read);
        assertTrue("empty heldIds round-trips correctly", read.heldIds.isEmpty());
        assertTrue("empty sent map round-trips correctly", read.sent.isEmpty());
        assertNull("null lastSentManifest round-trips correctly", read.lastSentManifest);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // writeSync
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void testWriteSync_itemKeyIsSYNC() {
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);
        store.writeSync("VIN001", emptySync(0L, 0L, null), NOW, NOW);

        assertEquals("exactly one item updated", 1, fake.updateItems.size());
        Map<String, AttributeValue> item = fake.updateItems.get(0);
        assertEquals("pk=vin must be VIN001", "VIN001", item.get("vin").s());
        assertEquals("sk must be SYNC", "SYNC", item.get("sk").s());
    }

    @Test
    public void testWriteSync_ttlApplied() {
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);
        store.writeSync("VIN001", emptySync(0L, 0L, null), NOW, NOW);

        Map<String, AttributeValue> item = fake.updateItems.get(0);
        long ttl = Long.parseLong(item.get("ttl").n());
        long expectedTtl = NOW / 1000L + LksSyncStore.ITEM_TTL_SECONDS;
        assertEquals("TTL must be now/1000 + 30 days", expectedTtl, ttl);
    }

    @Test
    public void testWriteSync_lastCheckinAtStored() {
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);
        long checkinAt = NOW - 5000L;
        store.writeSync("VIN001", emptySync(0L, 0L, null), checkinAt, NOW);

        Map<String, AttributeValue> item = fake.updateItems.get(0);
        assertEquals("lastCheckinAt must be stored (read by commands Lambda)",
                Long.toString(checkinAt), item.get(LksSyncStore.F_LAST_CHECKIN_AT).n());
    }

    @Test
    public void testWriteSync_sentEntryHasSentTemplateKey() {
        // M1 (mutant: sent entry SENT_TEMPLATE renamed)
        // The ingest Lambda reads sent_entry.get("template"); if the key name drifts, it
        // can't find the template name and rejects all data for the car.
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        Map<String, StateTemplateSync.SentEntry> sent = Collections.singletonMap(
                "lks:vehicle-status@abc123",
                sentEntry("vehicle-status", Arrays.asList(66), "manifest-v1", NOW));
        StateTemplateSync.SyncRecord record = new StateTemplateSync.SyncRecord(
                1L, NOW, "manifest-v1",
                Collections.emptySet(), 0L, 0, sent);
        store.writeSync("VIN001", record, NOW, NOW);

        Map<String, AttributeValue> item = fake.updateItems.get(0);
        Map<String, AttributeValue> sentMap = item.get(LksSyncStore.F_SENT).m();
        Map<String, AttributeValue> sentEntry = sentMap.get("lks:vehicle-status@abc123").m();

        // lks_items.SENT_TEMPLATE = "template"
        assertNotNull("sent entry must have key \"template\" (SENT_TEMPLATE)",
                sentEntry.get(LksSyncStore.SENT_TEMPLATE));
        assertEquals("vehicle-status", sentEntry.get(LksSyncStore.SENT_TEMPLATE).s());

        // lks_items.SENT_SIGNAL_IDS = "signalIds"
        assertNotNull("sent entry must have key \"signalIds\" (SENT_SIGNAL_IDS)",
                sentEntry.get(LksSyncStore.SENT_SIGNAL_IDS));
        List<AttributeValue> sigs = sentEntry.get(LksSyncStore.SENT_SIGNAL_IDS).l();
        assertEquals(1, sigs.size());
        assertEquals("66", sigs.get(0).n());

        // lks_items.SENT_MANIFEST = "manifest"
        assertNotNull("sent entry must have key \"manifest\" (SENT_MANIFEST)",
                sentEntry.get(LksSyncStore.SENT_MANIFEST));
        assertEquals("manifest-v1", sentEntry.get(LksSyncStore.SENT_MANIFEST).s());

        // lks_items.SENT_AT = "sentAt"
        assertNotNull("sent entry must have key \"sentAt\" (SENT_AT)",
                sentEntry.get(LksSyncStore.SENT_AT));
        assertEquals(Long.toString(NOW), sentEntry.get(LksSyncStore.SENT_AT).n());
    }

    // ═════════════════════════════════════════════════════════════════════════
    // writeStatus
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void testWriteStatus_skMustBeTEMPLATEPrefix() {
        // M4 (mutant: a write to SESSION# or SIGNAL# key)
        // spec § D6: "One writer per item kind": processor writes only SYNC and TEMPLATE# items.
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        StateTemplateStatus.Result r = statusResult(
                CheckinReconciler.Status.HEALTHY, "lks:t@abc", 1000L, null,
                Collections.emptyList());
        store.writeStatus("VIN001", "vehicle-status", "lks:vehicle-status@abc", null, r, NOW, NOW);

        assertEquals("exactly one item updated by writeStatus", 1, fake.updateItems.size());
        Map<String, AttributeValue> item = fake.updateItems.get(0);
        String sk = item.get("sk").s();

        assertTrue("writeStatus must write TEMPLATE# sort key (not SESSION# or SIGNAL#)",
                sk.startsWith(LksSyncStore.STATUS_SK_PREFIX));
        assertFalse("writeStatus must NOT write SESSION# key",
                sk.startsWith(LksSyncStore.SESSION_SK_PREFIX));
        assertFalse("writeStatus must NOT write SIGNAL# key",
                sk.startsWith(LksSyncStore.SIGNAL_SK_PREFIX));
        assertEquals("sk must be TEMPLATE#vehicle-status",
                "TEMPLATE#vehicle-status", sk);
    }

    @Test
    public void testWriteStatus_fieldsPresent() {
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        List<Integer> undecodable = Arrays.asList(999, 998);
        StateTemplateStatus.Result r = statusResult(
                CheckinReconciler.Status.OUTDATED, "lks:t@old", 2000L, "manifest changed",
                undecodable);
        store.writeStatus("VIN001", "t", "lks:t@new", null, r, NOW - 100L, NOW);

        Map<String, AttributeValue> item = fake.updateItems.get(0);
        assertEquals("vin pk", "VIN001", item.get("vin").s());
        assertEquals("syncId", "lks:t@new", item.get(LksSyncStore.F_SYNC_ID).s());
        assertEquals("syncStatus", "OUTDATED", item.get(LksSyncStore.F_SYNC_STATUS).s());
        assertEquals("carSyncId", "lks:t@old", item.get(LksSyncStore.F_CAR_SYNC_ID).s());
        assertEquals("carSyncSince", Long.toString(2000L),
                item.get(LksSyncStore.F_CAR_SYNC_SINCE).n());
        assertEquals("syncReason", "manifest changed",
                item.get(LksSyncStore.F_SYNC_REASON).s());
        // undecodableSignals
        List<AttributeValue> ud = item.get(LksSyncStore.F_UNDECODABLE_SIGNALS).l();
        assertEquals(2, ud.size());
        // lastCheckinAt
        assertEquals(Long.toString(NOW - 100L),
                item.get(LksSyncStore.F_LAST_CHECKIN_AT).n());
        // ttl
        long ttl = Long.parseLong(item.get(LksSyncStore.F_TTL).n());
        assertEquals(NOW / 1000L + LksSyncStore.ITEM_TTL_SECONDS, ttl);
    }

    @Test
    public void testWriteStatus_healthyState_optionalFieldsAbsent() {
        // HEALTHY with carSyncId and no reason: carSyncId must be present, syncReason absent
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        StateTemplateStatus.Result r = statusResult(
                CheckinReconciler.Status.HEALTHY, "lks:t@abc", 1000L, null,
                Collections.emptyList());
        store.writeStatus("VIN001", "t", "lks:t@abc", null, r, NOW, NOW);

        Map<String, AttributeValue> item = fake.updateItems.get(0);
        assertEquals("syncStatus", "HEALTHY", item.get(LksSyncStore.F_SYNC_STATUS).s());
        assertNotNull("carSyncId must be present for HEALTHY", item.get(LksSyncStore.F_CAR_SYNC_ID));
        assertNull("syncReason must be absent when null", item.get(LksSyncStore.F_SYNC_REASON));
        assertNull("undecodableSignals must be absent when empty",
                item.get(LksSyncStore.F_UNDECODABLE_SIGNALS));
    }

    @Test
    public void testWriteStatus_notSentState() {
        // NOT_SENT: carSyncId null → not in item; reason present
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        StateTemplateStatus.Result r = statusResult(
                CheckinReconciler.Status.NOT_SENT, null, 0L,
                "per-car limit of 20 exceeded", Collections.emptyList());
        store.writeStatus("VIN001", "t", "lks:t@abc", null, r, NOW, NOW);

        Map<String, AttributeValue> item = fake.updateItems.get(0);
        assertNull("carSyncId must be absent for NOT_SENT", item.get(LksSyncStore.F_CAR_SYNC_ID));
        assertEquals("syncReason must be present",
                "per-car limit of 20 exceeded", item.get(LksSyncStore.F_SYNC_REASON).s());
    }

    // ═════════════════════════════════════════════════════════════════════════
    // Parity test: Java constants must match lks_items.py
    // ═════════════════════════════════════════════════════════════════════════

    /**
     * Reads {@code services/_shared/lks_items.py} from the repository root and
     * verifies that every public static String field in {@link LksSyncStore} with
     * a matching name in the Python file carries the same value.
     *
     * <p>This prevents the two layers from drifting independently (spec T3.2a Accept
     * "a parity test reads lks_items.py and checks every Java constant").
     */
    @Test
    public void testParityWithLksItemsPy() throws Exception {
        File cwd = new File("").getAbsoluteFile();
        File lksItemsPath = new File(cwd, "../../services/_shared/lks_items.py");
        assertTrue("lks_items.py must exist at " + lksItemsPath.getAbsolutePath(),
                lksItemsPath.exists());

        String content = new String(
                Files.readAllBytes(lksItemsPath.toPath()), StandardCharsets.UTF_8);

        // Parse lines of the form: NAME = "value"  or  NAME = 'value'
        Map<String, String> pyConsts = new LinkedHashMap<>();
        Pattern pat = Pattern.compile(
                "^([A-Z][A-Z0-9_]+)\\s*=\\s*[\"']([^\"']*)[\"']",
                Pattern.MULTILINE);
        Matcher matcher = pat.matcher(content);
        while (matcher.find()) {
            pyConsts.put(matcher.group(1), matcher.group(2));
        }

        assertTrue("lks_items.py must define at least 10 constants", pyConsts.size() >= 10);

        // For each public static String field in LksSyncStore, assert it also exists in
        // lks_items.py with the same value.  This ensures the two layers cannot drift
        // independently (W4/parity suggestion: every public constant must be present there).
        int checked = 0;
        List<String> missing = new ArrayList<>();
        for (Field f : LksSyncStore.class.getDeclaredFields()) {
            if (!Modifier.isPublic(f.getModifiers())) continue;
            if (!Modifier.isStatic(f.getModifiers())) continue;
            if (f.getType() != String.class) continue;
            String javaName  = f.getName();
            String javaValue = (String) f.get(null);
            if (!pyConsts.containsKey(javaName)) {
                missing.add(javaName + " = \"" + javaValue + "\"");
            } else {
                assertEquals(
                        "LksSyncStore." + javaName + " must match lks_items.py",
                        pyConsts.get(javaName),
                        javaValue);
                checked++;
            }
        }
        assertTrue("Every public String constant in LksSyncStore must exist in lks_items.py."
                        + " Missing: " + missing,
                missing.isEmpty());
        assertTrue("parity test must verify at least 15 constants; checked " + checked,
                checked >= 15);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // Edge cases
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void testDesiredFor_vinWithNoAssignmentsReturnsBuiltInsOnly() {
        FakeDynamo fake = new FakeDynamo();
        fake.seedPk(TMPL_TABLE, "TEMPLATE#vehicle-status", "DEF",
                defItem("vehicle-status", Arrays.asList(66), true, true, 5000L));

        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);
        List<StateTemplateSync.Desired> desired = store.desiredFor("VIN_NO_ASSIGN", NOW);

        assertEquals("only built-ins when no assignments", 1, desired.size());
        assertEquals("vehicle-status", desired.get(0).name);
    }

    @Test
    public void testWriteSync_writesOnlyToVehicleStateTable() {
        // Guard: writeSync must write to vehicleStateTable, not to templatesTable.
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);
        store.writeSync("VIN001", emptySync(0L, 0L, null), NOW, NOW);

        // The only put must have gone to STATE_TABLE (checked via store internals:
        // the FakeDynamo stores items by table)
        Map<String, Map<String, AttributeValue>> stateItems =
                fake.tables.getOrDefault(STATE_TABLE, Collections.emptyMap());
        assertFalse("writeSync must write to vehicleStateTable", stateItems.isEmpty());

        Map<String, Map<String, AttributeValue>> tmplItems =
                fake.tables.getOrDefault(TMPL_TABLE, Collections.emptyMap());
        assertTrue("writeSync must NOT write to templatesTable", tmplItems.isEmpty());
    }

    @Test
    public void testWriteStatus_writesOnlyToVehicleStateTable() {
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        StateTemplateStatus.Result r = statusResult(
                CheckinReconciler.Status.HEALTHY, "lks:t@abc", 1L, null,
                Collections.emptyList());
        store.writeStatus("VIN001", "t", "lks:t@abc", null, r, NOW, NOW);

        Map<String, Map<String, AttributeValue>> tmplItems =
                fake.tables.getOrDefault(TMPL_TABLE, Collections.emptyMap());
        assertTrue("writeStatus must NOT write to templatesTable", tmplItems.isEmpty());
    }

    // ═════════════════════════════════════════════════════════════════════════
    // FG3.1 regression: REMOVE must fire for absent optional fields
    // ═════════════════════════════════════════════════════════════════════════

    /**
     * Catches mutant: REMOVE dropped from writeStatus.
     * A status written with {@code syncReason} and then rewritten without one must
     * have no {@code syncReason} in the stored item (stale field must not survive).
     */
    @Test
    public void testWriteStatus_syncReasonRemovedOnRewrite() {
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        // First write: status includes syncReason
        StateTemplateStatus.Result withReason = statusResult(
                CheckinReconciler.Status.OUTDATED, "lks:t@old", 1000L, "manifest changed",
                Collections.emptyList());
        store.writeStatus("VIN001", "t", "lks:t@new", null, withReason, NOW, NOW);

        Map<String, AttributeValue> item1 = fake.updateItems.get(0);
        assertNotNull("syncReason must be present after first write",
                item1.get(LksSyncStore.F_SYNC_REASON));

        // Second write: same VIN + template, no syncReason
        StateTemplateStatus.Result withoutReason = statusResult(
                CheckinReconciler.Status.HEALTHY, "lks:t@new", 2000L, null,
                Collections.emptyList());
        store.writeStatus("VIN001", "t", "lks:t@new", null, withoutReason, NOW + 1000L, NOW + 1000L);

        Map<String, AttributeValue> item2 = fake.updateItems.get(1);
        assertNull("syncReason must be absent after rewrite without reason (REMOVE must fire)",
                item2.get(LksSyncStore.F_SYNC_REASON));
    }

    // ═════════════════════════════════════════════════════════════════════════
    // writeStatus — strategy (FG3.3)
    // ═════════════════════════════════════════════════════════════════════════

    /**
     * Catches mutant: strategy not written.
     * A periodic template must have {@code strategy = {"periodic": {"periodMs": N}}} in the item.
     */
    @Test
    public void testWriteStatus_periodicStrategyWritten() {
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        StateTemplateStatus.Result r = statusResult(
                CheckinReconciler.Status.HEALTHY, "lks:t@abc", 1000L, null,
                Collections.emptyList());
        store.writeStatus("VIN001", "vehicle-status", "lks:vehicle-status@abc",
                5000L, r, NOW, NOW);

        Map<String, AttributeValue> item = fake.updateItems.get(0);
        assertNotNull("strategy must be written for periodic HEALTHY template",
                item.get(LksSyncStore.F_STRATEGY));
        Map<String, AttributeValue> strat = item.get(LksSyncStore.F_STRATEGY).m();
        assertNotNull("strategy map must exist", strat);
        assertNotNull("strategy must have 'periodic' key", strat.get("periodic"));
        Map<String, AttributeValue> per = strat.get("periodic").m();
        assertNotNull("periodic must have 'periodMs'", per.get("periodMs"));
        assertEquals("periodMs value", "5000", per.get("periodMs").n());
    }

    /**
     * Catches mutant: strategy not written (onChange variant).
     * An on-change template (periodMs=null) must have {@code strategy = {"onChange": {}}}.
     */
    @Test
    public void testWriteStatus_onChangeStrategyWritten() {
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        StateTemplateStatus.Result r = statusResult(
                CheckinReconciler.Status.PENDING, "lks:t@abc", 0L, "sent, not yet in a check-in",
                Collections.emptyList());
        store.writeStatus("VIN001", "t", "lks:t@abc",
                null /* onChange */, r, NOW, NOW);

        Map<String, AttributeValue> item = fake.updateItems.get(0);
        assertNotNull("strategy must be written for onChange PENDING template",
                item.get(LksSyncStore.F_STRATEGY));
        Map<String, AttributeValue> strat = item.get(LksSyncStore.F_STRATEGY).m();
        assertNotNull("strategy map must exist", strat);
        assertNotNull("strategy must have 'onChange' key", strat.get("onChange"));
        assertNull("onChange strategy must NOT have 'periodic' key", strat.get("periodic"));
    }

    /**
     * Catches mutant: NOT_SENT not REMOVing strategy.
     * A NOT_SENT status item must NOT carry a {@code strategy} attribute
     * (stale value from before unassign must not survive).
     */
    @Test
    public void testWriteStatus_notSentRemovesStrategy() {
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        // First write with a periodic strategy (simulates the template having been on the car)
        StateTemplateStatus.Result healthy = statusResult(
                CheckinReconciler.Status.HEALTHY, "lks:t@abc", 1000L, null,
                Collections.emptyList());
        store.writeStatus("VIN001", "t", "lks:t@abc", 5000L, healthy, NOW, NOW);

        Map<String, AttributeValue> item1 = fake.updateItems.get(0);
        assertNotNull("strategy must be present after HEALTHY write",
                item1.get(LksSyncStore.F_STRATEGY));

        // Second write: NOT_SENT (e.g. cap exceeded or unassigned)
        StateTemplateStatus.Result notSent = statusResult(
                CheckinReconciler.Status.NOT_SENT, null, 0L,
                "per-car limit of 20 exceeded", Collections.emptyList());
        store.writeStatus("VIN001", "t", "lks:t@abc", null, notSent, NOW + 1000L, NOW + 1000L);

        Map<String, AttributeValue> item2 = fake.updateItems.get(1);
        assertNull("strategy must be absent (REMOVEd) for NOT_SENT status",
                item2.get(LksSyncStore.F_STRATEGY));
    }

    // ═════════════════════════════════════════════════════════════════════════
    // readStatus (FG3.3)
    // ═════════════════════════════════════════════════════════════════════════

    /**
     * Catches mutant: readStatus ignoring carSyncSince.
     * A round-trip through writeStatus + readStatus must preserve carSyncSince.
     */
    @Test
    public void testReadStatus_roundTrip() {
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        long expectedCarSyncSince = 1_700_000_100_000L;
        StateTemplateStatus.Result r = statusResult(
                CheckinReconciler.Status.HEALTHY, "lks:t@abc", expectedCarSyncSince, null,
                Collections.emptyList());
        store.writeStatus("VIN001", "vehicle-status", "lks:vehicle-status@abc",
                5000L, r, NOW, NOW);

        LksSyncStore.StatusReadResult result = store.readStatus("VIN001", "vehicle-status");

        assertNotNull("readStatus must return non-null for a written item", result);
        assertEquals("status", CheckinReconciler.Status.HEALTHY, result.state.status);
        assertEquals("carSyncId", "lks:t@abc", result.state.carSyncId);
        assertEquals("carSyncSince must be preserved — not 0, not now",
                expectedCarSyncSince, result.state.carSyncSince);
        assertNull("syncReason must be null for HEALTHY", result.state.syncReason);
        assertEquals("stored syncId must be returned",
                "lks:vehicle-status@abc", result.syncId);
    }

    /**
     * FG3.6 A-W1: readStatus must return the item's own syncId alongside the CarState.
     * Catching mutant: readStatus drops syncId from result → result.syncId = null ≠ stored → FAIL.
     */
    @Test
    public void testReadStatus_returnsSyncId() {
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        // writeStatus sets F_SYNC_ID = "lks:vehicle-status@xyz99"
        StateTemplateStatus.Result r = statusResult(
                CheckinReconciler.Status.PENDING, null, 0L, "sent, not yet in a check-in",
                Collections.emptyList());
        store.writeStatus("VIN001", "vehicle-status", "lks:vehicle-status@xyz99",
                5000L, r, NOW, NOW);

        LksSyncStore.StatusReadResult result = store.readStatus("VIN001", "vehicle-status");
        assertNotNull("readStatus must return non-null", result);
        assertEquals("state status", CheckinReconciler.Status.PENDING, result.state.status);
        assertEquals("stored syncId must be returned — A-W1",
                "lks:vehicle-status@xyz99", result.syncId);
    }

    @Test
    public void testReadStatus_absentReturnsNull() {
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        assertNull("readStatus must return null when item is absent",
                store.readStatus("VIN_ABSENT", "vehicle-status"));
    }

    @Test
    public void testReadStatus_unparsableStatusReturnsNull() {
        FakeDynamo fake = new FakeDynamo();
        // Seed an item with an invalid syncStatus value
        fake.seedVin(STATE_TABLE, "VIN001", "TEMPLATE#t", Map.of(
                LksSyncStore.F_SYNC_STATUS, AttributeValue.fromS("INVALID_VALUE"),
                LksSyncStore.F_CAR_SYNC_SINCE, AttributeValue.fromN("12345")));

        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);
        assertNull("readStatus must return null when syncStatus is unparsable",
                store.readStatus("VIN001", "t"));
    }

    @Test
    public void testReadStatus_notSentStatePreserved() {
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        StateTemplateStatus.Result r = statusResult(
                CheckinReconciler.Status.NOT_SENT, null, 0L,
                "per-car limit of 20 exceeded", Collections.emptyList());
        store.writeStatus("VIN001", "t", "", null, r, NOW, NOW);

        LksSyncStore.StatusReadResult result = store.readStatus("VIN001", "t");
        assertNotNull("readStatus must return non-null for NOT_SENT item", result);
        assertEquals("status", CheckinReconciler.Status.NOT_SENT, result.state.status);
        assertNull("carSyncId must be null for NOT_SENT", result.state.carSyncId);
        assertEquals("syncReason must be preserved",
                "per-car limit of 20 exceeded", result.state.syncReason);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // FG3.1 regression (continued): REMOVE in writeSync
    // ═════════════════════════════════════════════════════════════════════════

    /**
     * Catches mutant: REMOVE dropped from writeSync.
     * A SYNC item written with {@code lastSentManifest} and then rewritten without one
     * must have no {@code lastSentManifest} in the stored item.
     */
    @Test
    public void testWriteSync_lastSentManifestRemovedOnRewrite() {
        FakeDynamo fake = new FakeDynamo();
        LksSyncStore store = new LksSyncStore(fake, TMPL_TABLE, STATE_TABLE);

        // First write: with lastSentManifest
        StateTemplateSync.SyncRecord withManifest = emptySync(1L, NOW, "manifest-v1");
        store.writeSync("VIN001", withManifest, NOW, NOW);

        Map<String, AttributeValue> item1 = fake.updateItems.get(0);
        assertNotNull("lastSentManifest must be present after first write",
                item1.get(LksSyncStore.F_LAST_SENT_MANIFEST));
        assertEquals("manifest-v1", item1.get(LksSyncStore.F_LAST_SENT_MANIFEST).s());

        // Second write: same VIN, without lastSentManifest
        StateTemplateSync.SyncRecord withoutManifest = emptySync(2L, NOW + 1000L, null);
        store.writeSync("VIN001", withoutManifest, NOW + 1000L, NOW + 1000L);

        Map<String, AttributeValue> item2 = fake.updateItems.get(1);
        assertNull("lastSentManifest must be absent after rewrite without manifest (REMOVE must fire)",
                item2.get(LksSyncStore.F_LAST_SENT_MANIFEST));
    }
}
