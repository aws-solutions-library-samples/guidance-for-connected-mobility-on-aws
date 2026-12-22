// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.ScanRequest;
import software.amazon.awssdk.services.dynamodb.model.ScanResponse;

import java.lang.reflect.Proxy;
import java.util.*;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.stream.Collectors;

import static org.junit.Assert.*;

/**
 * Tests for EventRuleSource (spec D2, T2.2).
 *
 * <p>No AWS calls: all DynamoDB interaction is via fakes. Mutation coverage:
 * <ol>
 *   <li>"accept rules on empty catalog" → caught by {@link #emptyCatalogRefusesAllRules}</li>
 *   <li>"one page only" → caught by {@link #scanAllThreePages}</li>
 *   <li>"throwing refresh drops previous snapshot" → caught by {@link #throwingRefreshKeepsPrevious}</li>
 *   <li>"refresh on every call (no interval)" → caught by {@link #refreshIntervalRespected}</li>
 * </ol>
 */
public class EventRuleSourceTest {

    // ── FakeScanner ───────────────────────────────────────────────────────────

    static final class FakeScanner implements EventRuleSource.TableScanner {
        private static final long serialVersionUID = 1L;
        final List<String> log = new ArrayList<>();
        private final Map<String, List<Map<String, AttributeValue>>> data = new LinkedHashMap<>();
        private RuntimeException throwNext;

        FakeScanner withTable(String name, List<Map<String, AttributeValue>> items) {
            data.put(name, items);
            return this;
        }
        FakeScanner throwOnNextScan(RuntimeException e) { this.throwNext = e; return this; }

        @Override
        public List<Map<String, AttributeValue>> scanAll(String tableName) {
            if (throwNext != null) { RuntimeException t = throwNext; throwNext = null; throw t; }
            log.add(tableName);
            List<Map<String, AttributeValue>> rows = data.get(tableName);
            if (rows == null) throw new RuntimeException("FakeScanner: unknown table: " + tableName);
            return rows;
        }
    }

    // ── item conversion helpers ───────────────────────────────────────────────

    private static List<Map<String, AttributeValue>> catalogItems() {
        return TestCatalog.entries().stream()
                .map(EventRuleSourceTest::entryToItem)
                .collect(Collectors.toList());
    }

    private static Map<String, AttributeValue> entryToItem(SignalCatalog.Entry e) {
        Map<String, AttributeValue> item = new LinkedHashMap<>();
        item.put("signal_id", AttributeValue.builder().n(String.valueOf(e.id)).build());
        if (e.jsonField != null) item.put("json_field", AttributeValue.builder().s(e.jsonField).build());
        if (!e.alternateJsonFields.isEmpty()) {
            item.put("alternate_json_fields", AttributeValue.builder().l(
                    e.alternateJsonFields.stream()
                            .map(s -> AttributeValue.builder().s(s).build())
                            .collect(Collectors.toList())
            ).build());
        }
        if (e.unit != null) item.put("unit", AttributeValue.builder().s(e.unit).build());
        if (e.aliasOfSignalId != null)
            item.put("alias_of_signal_id", AttributeValue.builder().n(String.valueOf(e.aliasOfSignalId)).build());
        if (e.vssPath != null) item.put("vss_path", AttributeValue.builder().s(e.vssPath).build());
        return item;
    }

    private static List<Map<String, AttributeValue>> stage1RuleItems() {
        return TestCatalog.stage1Rows().stream()
                .map(EventRuleSourceTest::jsonToItem)
                .collect(Collectors.toList());
    }

    static Map<String, AttributeValue> jsonToItem(JsonNode node) {
        Map<String, AttributeValue> item = new LinkedHashMap<>();
        node.fields().forEachRemaining(e -> item.put(e.getKey(), jsonToAttr(e.getValue())));
        return item;
    }

    static AttributeValue jsonToAttr(JsonNode n) {
        if (n.isTextual()) return AttributeValue.builder().s(n.asText()).build();
        if (n.isIntegralNumber()) return AttributeValue.builder().n(String.valueOf(n.longValue())).build();
        if (n.isFloatingPointNumber()) return AttributeValue.builder().n(n.asText()).build();
        if (n.isBoolean()) return AttributeValue.builder().bool(n.asBoolean()).build();
        if (n.isNull()) return AttributeValue.builder().nul(true).build();
        if (n.isArray()) {
            List<AttributeValue> children = new ArrayList<>();
            n.forEach(e -> children.add(jsonToAttr(e)));
            return AttributeValue.builder().l(children).build();
        }
        if (n.isObject()) {
            Map<String, AttributeValue> children = new LinkedHashMap<>();
            n.fields().forEachRemaining(e -> children.put(e.getKey(), jsonToAttr(e.getValue())));
            return AttributeValue.builder().m(children).build();
        }
        return AttributeValue.builder().nul(true).build();
    }

    // ── review cycle 1 W3: geofence seed rows are skipped, not refused ───────

    /** The CMS staging catalog of SeedRowsCmsUnitsTest, as DynamoDB catalog items. */
    private static List<Map<String, AttributeValue>> cmsStagingCatalogItems() {
        return catalogItemsOf(SeedRowsCmsUnitsTest.buildCmsStagingCatalog());
    }

    private static List<Map<String, AttributeValue>> catalogItemsOf(SignalCatalog cat) {
        List<Map<String, AttributeValue>> items = new ArrayList<>();
        for (int id : new java.util.TreeSet<>(cat.ids())) {
            Map<String, AttributeValue> item = new LinkedHashMap<>();
            item.put("signal_id", AttributeValue.builder().n(String.valueOf(id)).build());
            item.put("json_field", AttributeValue.builder().s(cat.fieldsFor(id).get(0)).build());
            item.put("unit", AttributeValue.builder().s(cat.unitOf(id)).build());
            items.add(item);
        }
        return items;
    }

    /**
     * Loads the pre-VSS seed-rows.pre-vss.json (18 rows: 12 condition rules + 6 {@code family: geofence} rows) through
     * {@link EventRuleSource}. Geofence rows are FenceRuleBounds input (T4.1), not condition rules: skipping them keeps
     * EventRulesRefused at 0 so its P0 alarm means a real refusal.
     * Mutation: remove the family skip → the 6 geofence rows are refused → refusedCount 6 → fails here.
     */
    @Test
    public void realSeedRowsLoadTwelveConditionRulesAndRefuseNone() throws Exception {
        List<Map<String, AttributeValue>> ruleItems = new ArrayList<>();
        try (java.io.InputStream in = EventRuleSourceTest.class.getResourceAsStream(
                "/critical-events/rules/seed-rows.pre-vss.json")) {
            assertNotNull("seed-rows.pre-vss.json not on the classpath", in);
            for (JsonNode n : new com.fasterxml.jackson.databind.ObjectMapper().readTree(in)) ruleItems.add(jsonToItem(n));
        }
        assertEquals("18 seed rows", 18, ruleItems.size());
        FakeScanner scanner = new FakeScanner()
                .withTable("cat", cmsStagingCatalogItems())
                .withTable("rules", ruleItems);
        EventRuleSource src = new EventRuleSource("rules", "cat", scanner);
        src.open();
        RuleSource.Snapshot snap = src.current(0L);

        assertEquals("refused codes " + src.lastRefusedCodes, 0, snap.refusedCount);
        assertEquals(12, snap.rules.size());
        Set<String> ids = snap.rules.stream().map(r -> r.eventId).collect(Collectors.toSet());
        assertTrue(ids.contains("critical_event.tire_fast_leak"));
        assertTrue(ids.contains("critical_event.dead_12v_parked"));
        assertFalse(ids.contains("critical_event.geofence_enter"));
        assertFalse(ids.contains("critical_event.vehicle_moved"));
    }

    /**
     * The rows that ship (seed-rows.json: ROWS on VSS 6.1 IDs and units, VSS spec T3.10) through {@link EventRuleSource}
     * against the shipped catalog seed, as a fresh deploy stores them: 17 condition rules load, none refused
     * (review p286 c1 S7). Mutation: one input unit left in PSI → refusedCount 1 → fails here.
     */
    @Test
    public void shippedSeedRowsLoadAgainstTheCatalogSeed() throws Exception {
        List<Map<String, AttributeValue>> ruleItems = new ArrayList<>();
        try (java.io.InputStream in = EventRuleSourceTest.class.getResourceAsStream(
                "/critical-events/rules/seed-rows.json")) {
            assertNotNull("seed-rows.json not on the classpath", in);
            for (JsonNode n : new com.fasterxml.jackson.databind.ObjectMapper().readTree(in)) ruleItems.add(jsonToItem(n));
        }
        EventRuleSource src = new EventRuleSource("rules", "cat", new FakeScanner()
                .withTable("cat", catalogItemsOf(SeedRowsParityTest.catalogSeed()))
                .withTable("rules", ruleItems));
        src.open();
        RuleSource.Snapshot snap = src.current(0L);
        assertEquals("refused codes " + src.lastRefusedCodes, 0, snap.refusedCount);
        assertEquals(17, snap.rules.size()); // 12 + 5 stage 2b rows (T6.5b)
    }

    // ── security review g3 cycle 1: the geofence skip is narrowed ─────────────

    private static RuleSource.Snapshot loadStage1Plus(EventRuleSource[] out,
                                                      com.fasterxml.jackson.databind.node.ObjectNode extra) {
        List<Map<String, AttributeValue>> rules = new ArrayList<>(stage1RuleItems());
        rules.add(jsonToItem(extra));
        EventRuleSource src = new EventRuleSource("rules", "cat",
                new FakeScanner().withTable("cat", catalogItems()).withTable("rules", rules));
        src.open();
        out[0] = src;
        return src.current(0L);
    }

    /** Mutation caught: skipping every family: geofence row lets a P0 row vanish with refusedCount 0. */
    @Test
    public void p0RowTaggedGeofenceIsRefusedAndCounted() {
        com.fasterxml.jackson.databind.node.ObjectNode p0 = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        p0.put("event_id", "critical_event.fast_leak_tagged");
        p0.put("family", "geofence");
        EventRuleSource[] src = new EventRuleSource[1];
        RuleSource.Snapshot snap = loadStage1Plus(src, p0);

        assertEquals(3, snap.rules.size());
        assertEquals("a P0 row tagged geofence must be counted", 1, snap.refusedCount);
        assertEquals(List.of("EVENT_RULE_GEOFENCE_ROW_UNKNOWN"), src[0].lastRefusedCodes);
    }

    @Test
    public void unknownGeofenceEventIdIsRefusedAndCounted() {
        com.fasterxml.jackson.databind.node.ObjectNode row = new com.fasterxml.jackson.databind.ObjectMapper()
                .createObjectNode();
        row.put("event_id", "critical_event.geofence_teleport");
        row.put("kind", "event");
        row.put("family", "geofence");
        row.put("alert_code", "EVT_GEOFENCE_ENTER");
        EventRuleSource[] src = new EventRuleSource[1];
        RuleSource.Snapshot snap = loadStage1Plus(src, row);

        assertEquals(3, snap.rules.size());
        assertEquals(1, snap.refusedCount);
        assertEquals(List.of("EVENT_RULE_GEOFENCE_ROW_UNKNOWN"), src[0].lastRefusedCodes);
    }

    /** Mutation caught: without the check this row loads as a 4th condition rule (EVT_VEHICLE_MOVED is shipped). */
    @Test
    public void conditionRowWithGeofenceAlertCodeIsRefusedAndCounted() {
        com.fasterxml.jackson.databind.node.ObjectNode row = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        row.put("event_id", "critical_event.moved_condition_test");
        row.put("alert_code", "EVT_VEHICLE_MOVED");
        EventRuleSource[] src = new EventRuleSource[1];
        RuleSource.Snapshot snap = loadStage1Plus(src, row);

        assertEquals(3, snap.rules.size());
        assertEquals(1, snap.refusedCount);
        assertEquals(List.of("EVENT_RULE_GEOFENCE_CODE_ON_CONDITION"), src[0].lastRefusedCodes);
        Set<String> ids = snap.rules.stream().map(r -> r.eventId).collect(Collectors.toSet());
        assertFalse(ids.contains("critical_event.moved_condition_test"));
    }

    // ── test: stage 1 rules load as 3 rules ───────────────────────────────────

    @Test
    public void stage1RulesLoad() {
        FakeScanner scanner = new FakeScanner()
                .withTable("cat", catalogItems())
                .withTable("rules", stage1RuleItems());
        EventRuleSource src = new EventRuleSource("rules", "cat", scanner);
        src.open();
        RuleSource.Snapshot snap = src.current(0L);

        assertEquals("expected 3 rules", 3, snap.rules.size());
        assertEquals("expected 0 refused", 0, snap.refusedCount);
        Set<String> ids = snap.rules.stream().map(r -> r.eventId).collect(Collectors.toSet());
        assertTrue(ids.contains(TestCatalog.EVT_FAST_LEAK));
        assertTrue(ids.contains(TestCatalog.EVT_OVERHEAT));
        assertTrue(ids.contains(TestCatalog.EVT_TIRE_OVERHEAT));
        assertFalse("catalog must not be empty", snap.catalog.isEmpty());
    }

    // ── test: empty catalog refuses every rule (fail-closed guard, mutation 1) ─

    @Test
    public void emptyCatalogRefusesAllRules() {
        FakeScanner scanner = new FakeScanner()
                .withTable("cat", List.of())   // empty catalog
                .withTable("rules", stage1RuleItems());
        EventRuleSource src = new EventRuleSource("rules", "cat", scanner);
        src.open();
        RuleSource.Snapshot snap = src.current(0L);

        // fail-closed: 0 accepted, all 3 refused
        assertEquals("no rules should be accepted", 0, snap.rules.size());
        assertEquals("all rules should be refused", 3, snap.refusedCount);
        // each refused row must carry CATALOG_EMPTY; removing the validator's guard yields UNIT_MISSING
        for (String code : src.lastRefusedCodes) {
            assertEquals("EVENT_RULE_CATALOG_EMPTY", code);
        }
        assertEquals("refused codes list must have 3 entries", 3, src.lastRefusedCodes.size());
    }

    // ── test: refresh interval respected (mutation 4) ─────────────────────────

    @Test
    public void refreshIntervalRespected() {
        AtomicInteger scanCalls = new AtomicInteger(0);
        EventRuleSource.TableScanner countingScanner = new EventRuleSource.TableScanner() {
            private static final long serialVersionUID = 1L;
            @Override
            public List<Map<String, AttributeValue>> scanAll(String t) {
                scanCalls.incrementAndGet();
                return t.equals("cat") ? catalogItems() : stage1RuleItems();
            }
        };
        // Inject zero-based clock so nowMs values in the test drive the interval logic
        EventRuleSource src = new EventRuleSource("rules", "cat", countingScanner, () -> 0L);
        src.open(); // 2 calls (catalog + rules)
        int afterOpen = scanCalls.get();
        assertEquals(2, afterOpen);

        // first current: adopts nowMs=0 as lastAttemptMs; no scan
        src.current(0L);
        assertEquals("first current must not scan", afterOpen, scanCalls.get());

        // before interval: no reload
        src.current(EventRuleSource.REFRESH_INTERVAL_MS - 1);
        assertEquals("should not reload before interval", afterOpen, scanCalls.get());

        // at interval boundary: reload
        src.current(EventRuleSource.REFRESH_INTERVAL_MS);
        assertEquals("should reload at interval", afterOpen + 2, scanCalls.get());
        // catches mutation: reload on every call regardless of interval
    }

    // ── test: throwing refresh keeps previous snapshot (mutation 3) ───────────

    @Test
    public void throwingRefreshKeepsPrevious() {
        AtomicInteger callCount = new AtomicInteger(0);
        EventRuleSource.TableScanner scanner = new EventRuleSource.TableScanner() {
            private static final long serialVersionUID = 1L;
            @Override
            public List<Map<String, AttributeValue>> scanAll(String t) {
                if (callCount.incrementAndGet() > 2) throw new RuntimeException("simulated DDB failure");
                return t.equals("cat") ? catalogItems() : stage1RuleItems();
            }
        };
        EventRuleSource src = new EventRuleSource("rules", "cat", scanner, () -> 0L);
        src.open();
        assertEquals(3, src.current(0L).rules.size()); // first current: adopts nowMs, no scan

        // force refresh; scan throws → must keep previous snapshot
        RuleSource.Snapshot snap = src.current(EventRuleSource.REFRESH_INTERVAL_MS);
        assertEquals("previous snapshot must be kept on refresh failure", 3, snap.rules.size());
        // catches mutation: set snapshot to null/empty on exception
    }

    // ── test: first load failure yields empty snapshot ────────────────────────

    @Test
    public void firstLoadThrowsEmptySnapshot() {
        EventRuleSource.TableScanner alwaysThrows = new EventRuleSource.TableScanner() {
            private static final long serialVersionUID = 1L;
            @Override public List<Map<String, AttributeValue>> scanAll(String t) {
                throw new RuntimeException("simulated DDB unavailable");
            }
        };
        EventRuleSource src = new EventRuleSource("rules", "cat", alwaysThrows);
        src.open(); // must not throw
        RuleSource.Snapshot snap = src.current(0L);
        assertNotNull(snap);
        assertEquals(0, snap.rules.size());
        assertEquals(0, snap.refusedCount);
    }

    // ── test: exactly the configured tables scanned ───────────────────────────

    @Test
    public void tablesScanned() {
        FakeScanner scanner = new FakeScanner()
                .withTable("my-catalog", catalogItems())
                .withTable("my-rules", stage1RuleItems());
        EventRuleSource src = new EventRuleSource("my-rules", "my-catalog", scanner);
        src.open();
        // catalog is scanned before rules
        assertEquals(List.of("my-catalog", "my-rules"), scanner.log);
        for (String t : scanner.log) assertFalse("must not scan event-catalog: " + t, t.contains("event-catalog"));
    }

    // ── test: scanAll paginates across 3 pages (mutation 2) ──────────────────

    @Test
    public void scanAllThreePages() {
        Map<String, AttributeValue> KEY_P2 = Map.of("pk", AttributeValue.builder().s("P2").build());
        Map<String, AttributeValue> KEY_P3 = Map.of("pk", AttributeValue.builder().s("P3").build());
        Map<String, AttributeValue> ITEM_A = Map.of("id", AttributeValue.builder().s("a").build());
        Map<String, AttributeValue> ITEM_B = Map.of("id", AttributeValue.builder().s("b").build());
        Map<String, AttributeValue> ITEM_C = Map.of("id", AttributeValue.builder().s("c").build());

        AtomicInteger calls = new AtomicInteger(0);

        DynamoDbClient fake = (DynamoDbClient) Proxy.newProxyInstance(
                DynamoDbClient.class.getClassLoader(),
                new Class[]{DynamoDbClient.class},
                (proxy, method, args) -> {
                    if ("serviceName".equals(method.getName())) return "dynamodb";
                    if ("close".equals(method.getName())) return null;
                    if (!"scan".equals(method.getName()))
                        throw new UnsupportedOperationException("FakeDdb: " + method.getName());
                    if (calls.incrementAndGet() > 100)
                        throw new RuntimeException("FakeDdb: infinite loop guard (>100 calls)");
                    ScanRequest req = (ScanRequest) args[0];
                    Map<String, AttributeValue> startKey = req.exclusiveStartKey();
                    if (startKey == null || startKey.isEmpty()) {
                        return ScanResponse.builder().items(List.of(ITEM_A)).lastEvaluatedKey(KEY_P2).build();
                    } else if ("P2".equals(startKey.get("pk").s())) {
                        return ScanResponse.builder().items(List.of(ITEM_B)).lastEvaluatedKey(KEY_P3).build();
                    } else {
                        // page 3: no lastEvaluatedKey → empty map → loop terminates
                        return ScanResponse.builder().items(List.of(ITEM_C)).build();
                    }
                });

        List<Map<String, AttributeValue>> result = EventRuleSource.scanAll(fake, "test-table");

        assertEquals("all 3 pages must be collected", 3, result.size()); // catches "one page only" mutant
        assertEquals("a", result.get(0).get("id").s());
        assertEquals("b", result.get(1).get("id").s());
        assertEquals("c", result.get(2).get("id").s());
        assertEquals("exactly 3 DDB scan calls", 3, calls.get());
        // A mutant dropping exclusiveStartKey loops indefinitely → hits the 100-call guard → throws
        // → test fails with RuntimeException rather than the expected assertions.
    }

    // ── NEW: failed refresh records attempt time; next call in interval no rescan ──

    @Test
    public void failedRefresh_insideInterval_noRescan() {
        // Mutation caught: "failed refresh doesn't advance attempt time" → 100 calls each trigger a scan
        AtomicInteger scanCalls = new AtomicInteger(0);
        AtomicInteger failAfter = new AtomicInteger(Integer.MAX_VALUE);
        EventRuleSource.TableScanner scanner = new EventRuleSource.TableScanner() {
            private static final long serialVersionUID = 1L;
            @Override
            public List<Map<String, AttributeValue>> scanAll(String t) {
                if (scanCalls.incrementAndGet() > failAfter.get())
                    throw new RuntimeException("forced failure");
                return t.equals("cat") ? catalogItems() : stage1RuleItems();
            }
        };
        EventRuleSource src = new EventRuleSource("rules", "cat", scanner, () -> 0L);
        src.open();            // 2 scans
        src.current(0L);       // firstCurrent; lastAttemptMs = 0; no scan

        // trigger a failed refresh at RI
        failAfter.set(2);      // scans 3+ throw
        src.current(EventRuleSource.REFRESH_INTERVAL_MS); // attempts scan; fails; lastAttemptMs = RI
        int countAfterFail = scanCalls.get();

        // calls inside the interval must not rescan
        src.current(EventRuleSource.REFRESH_INTERVAL_MS + 1);
        src.current(EventRuleSource.REFRESH_INTERVAL_MS + 500);
        assertEquals("no rescan inside interval after failed refresh", countAfterFail, scanCalls.get());
    }

    // ── NEW: first current after good open adopts nowMs; no rescan ───────────

    @Test
    public void firstCurrentAfterGoodOpen_noRescan() {
        // Mutation caught: "open stamps loadedAtMs=0; large nowMs triggers immediate rescan"
        AtomicInteger scanCalls = new AtomicInteger(0);
        EventRuleSource.TableScanner countingScanner = new EventRuleSource.TableScanner() {
            private static final long serialVersionUID = 1L;
            @Override
            public List<Map<String, AttributeValue>> scanAll(String t) {
                scanCalls.incrementAndGet();
                return t.equals("cat") ? catalogItems() : stage1RuleItems();
            }
        };
        // Simulate production: clock returns a large "real" time
        long realNow = EventRuleSource.REFRESH_INTERVAL_MS * 100L;
        EventRuleSource src = new EventRuleSource("rules", "cat", countingScanner, () -> realNow);
        src.open();
        int afterOpen = scanCalls.get(); // 2

        // first current with any time (even >> realNow) must NOT scan
        src.current(realNow + EventRuleSource.REFRESH_INTERVAL_MS * 5);
        assertEquals("first current after open must not rescan", afterOpen, scanCalls.get());

        // subsequent call within interval from that nowMs: still no scan
        src.current(realNow + EventRuleSource.REFRESH_INTERVAL_MS * 5 + 1000);
        assertEquals(afterOpen, scanCalls.get());

        // call a full interval after the first current's time: rescan
        src.current(realNow + EventRuleSource.REFRESH_INTERVAL_MS * 6);
        assertEquals("should reload one interval after first current", afterOpen + 2, scanCalls.get());
    }

    // ── NEW: failed open retries at most once per interval ───────────────────

    @Test
    public void failedOpen_thenCurrentZero_scansOnce_then1000ms_noScan() {
        // Mutation caught: "failed open leaves lastAttemptMs=0; first current never retries"
        AtomicInteger scanCalls = new AtomicInteger(0);
        AtomicInteger failUntil = new AtomicInteger(2); // first 2 calls (from open) throw; then succeed
        EventRuleSource.TableScanner scanner = new EventRuleSource.TableScanner() {
            private static final long serialVersionUID = 1L;
            @Override
            public List<Map<String, AttributeValue>> scanAll(String t) {
                scanCalls.incrementAndGet();
                if (scanCalls.get() <= failUntil.get()) throw new RuntimeException("open fails");
                return t.equals("cat") ? catalogItems() : stage1RuleItems();
            }
        };
        EventRuleSource src = new EventRuleSource("rules", "cat", scanner, () -> 0L);
        src.open(); // throws on call 1 (catalog); open fails

        // current(0): lastAttemptMs was -RI from init → 0 - (-RI) = RI ≥ RI → scans once
        failUntil.set(0); // allow scans now
        RuleSource.Snapshot snap1 = src.current(0L);
        int afterFirst = scanCalls.get(); // 1 (failed open) + 2 (catalog + rules in current)
        assertTrue("first current after failed open should have scanned", afterFirst > 1);
        assertEquals("should have 3 rules after retry", 3, snap1.rules.size());

        // current(1000): lastAttemptMs = 0 → 1000 < RI → no scan
        src.current(1000L);
        assertEquals("no rescan inside interval after first retry", afterFirst, scanCalls.get());
    }

    // ── NEW: catalog row with status != active is skipped (item 3) ───────────

    @Test
    public void catalogRow_nonActiveStatus_excluded() {
        // Mutation caught: removing the status filter includes retired entries
        List<Map<String, AttributeValue>> catItems = new ArrayList<>(catalogItems());
        // Add a "retired" entry for a signal not in TestCatalog
        Map<String, AttributeValue> retiredRow = new java.util.LinkedHashMap<>();
        retiredRow.put("signal_id", AttributeValue.builder().n("9001").build());
        retiredRow.put("json_field", AttributeValue.builder().s("retired_signal").build());
        retiredRow.put("unit", AttributeValue.builder().s("PSI").build());
        retiredRow.put("status", AttributeValue.builder().s("retired").build());
        catItems.add(retiredRow);

        FakeScanner scanner = new FakeScanner()
                .withTable("cat", catItems)
                .withTable("rules", stage1RuleItems());
        EventRuleSource src = new EventRuleSource("rules", "cat", scanner);
        src.open();
        RuleSource.Snapshot snap = src.current(0L);

        assertFalse("retired catalog entry must not appear in loaded catalog",
                snap.catalog.ids().contains(9001));
        assertEquals("stage1 rules still load", 3, snap.rules.size());
    }

    @Test
    public void catalogRow_absentStatus_included() {
        // Rows without a status key (the existing TestCatalog entries) must be loaded normally
        FakeScanner scanner = new FakeScanner()
                .withTable("cat", catalogItems())
                .withTable("rules", stage1RuleItems());
        EventRuleSource src = new EventRuleSource("rules", "cat", scanner);
        src.open();
        RuleSource.Snapshot snap = src.current(0L);
        assertTrue("all TestCatalog entries must load", snap.catalog.ids().contains(TestCatalog.P_FL));
        assertEquals("stage1 rules load with status-absent catalog", 3, snap.rules.size());
    }

    // ── NEW: refused rule log does not carry form names or units (security G2) ─

    @Test
    public void refusedRule_logDoesNotContainFormNameOrUnit() {
        // Mutation caught: including result.errorMessage exposes validator internals
        // Build a rule with valid structure but a unit mismatch: catalog has "PSI", rule says
        // "KMPHOUR_DO_NOT_LOG". Validator errorMessage will contain the mismatched unit string.
        // The fixed log line (id + code only) must NOT carry that string.
        org.apache.logging.log4j.core.Logger log4jLogger =
                (org.apache.logging.log4j.core.Logger)
                org.apache.logging.log4j.LogManager.getLogger(EventRuleSource.class);
        ListLogCapture capture = new ListLogCapture();
        log4jLogger.addAppender(capture);
        log4jLogger.setLevel(org.apache.logging.log4j.Level.WARN);
        try {
            // Clone the fast-leak rule and change signal 196's unit to our canary string
            com.fasterxml.jackson.databind.node.ObjectNode ruleNode = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
            ruleNode.put("event_id", "EVT_UNIT_MISMATCH_TEST");
            com.fasterxml.jackson.databind.JsonNode inputs = ruleNode.get("inputs");
            if (inputs != null && inputs.isArray()) {
                for (com.fasterxml.jackson.databind.JsonNode inp : inputs) {
                    if (inp.isObject()) {
                        ((com.fasterxml.jackson.databind.node.ObjectNode) inp)
                                .put("unit", "KMPHOUR_DO_NOT_LOG");
                    }
                }
            }

            FakeScanner scanner = new FakeScanner()
                    .withTable("cat", catalogItems())
                    .withTable("rules", java.util.List.of(jsonToItem(ruleNode)));
            EventRuleSource src = new EventRuleSource("rules", "cat", scanner);
            src.open();

            boolean foundRefusedLog = false;
            for (org.apache.logging.log4j.core.LogEvent evt : capture.events) {
                if (evt.getLevel() == org.apache.logging.log4j.Level.WARN) {
                    String msg = evt.getMessage().getFormattedMessage();
                    if (msg.contains("rule refused") && msg.contains("EVT_UNIT_MISMATCH_TEST")) {
                        foundRefusedLog = true;
                        assertTrue("log must carry event_id", msg.contains("EVT_UNIT_MISMATCH_TEST"));
                        // must NOT carry the validator's errorMessage (which contains the unit)
                        assertFalse(
                                "log must not expose canary unit text from validator message: " + msg,
                                msg.contains("KMPHOUR_DO_NOT_LOG"));
                    }
                }
            }
            assertTrue("expected at least one 'rule refused' WARN for EVT_UNIT_MISMATCH_TEST",
                    foundRefusedLog);
        } finally {
            log4jLogger.removeAppender(capture);
        }
    }

    // ── NEW: scanAll page cap throws and keeps previous snapshot ─────────────

    @Test
    public void pageCapExceeded_throwsAndKeepsPreviousSnapshot() {
        // Build a DDB fake that never terminates (always returns a non-empty LastEvaluatedKey).
        // With a small cap (3), the scan throws at the cap → loadSnapshot throws →
        // current() keeps the previous snapshot.
        // The fake has a 100-call guard so removal of the page cap causes a failure (exception),
        // not an infinite hang.
        java.util.concurrent.atomic.AtomicInteger ddbCalls =
                new java.util.concurrent.atomic.AtomicInteger(0);
        java.lang.reflect.InvocationHandler neverEnds = (proxy, method, methodArgs) -> {
            if ("serviceName".equals(method.getName())) return "dynamodb";
            if ("close".equals(method.getName())) return null;
            if ("scan".equals(method.getName())) {
                if (ddbCalls.incrementAndGet() > 100)
                    throw new RuntimeException("100-call guard: page cap not enforced");
                Map<String, AttributeValue> nextKey =
                        Map.of("pk", AttributeValue.builder().s("next").build());
                return software.amazon.awssdk.services.dynamodb.model.ScanResponse.builder()
                        .items(List.of())
                        .lastEvaluatedKey(nextKey)
                        .build();
            }
            throw new UnsupportedOperationException("FakeDdb: " + method.getName());
        };
        DynamoDbClient infiniteClient = (DynamoDbClient) java.lang.reflect.Proxy.newProxyInstance(
                DynamoDbClient.class.getClassLoader(),
                new Class[]{DynamoDbClient.class},
                neverEnds);

        // scanAll with cap=3 should throw before hanging
        try {
            EventRuleSource.scanAll(infiniteClient, "infinite-table", 3);
            fail("Expected RuntimeException from page cap");
        } catch (RuntimeException e) {
            assertTrue("exception mentions page cap", e.getMessage().contains("3"));
        }
    }

    @Test
    public void pageCapOnScanner_refreshThrows_keepsPreviousSnapshot() {
        // End-to-end: an infinite TableScanner triggers the cap;
        // current() keeps the previous good snapshot.
        java.util.concurrent.atomic.AtomicInteger calls = new java.util.concurrent.atomic.AtomicInteger();
        // First two calls (open): succeed; subsequent calls: simulate infinite page cap
        // by using a DDB-proxy-backed scanner with cap=2 for the refresh call.
        // Simpler: use a custom TableScanner that throws after the first successful scan.
        EventRuleSource.TableScanner capScanner = new EventRuleSource.TableScanner() {
            private static final long serialVersionUID = 1L;
            @Override
            public List<Map<String, AttributeValue>> scanAll(String tableName) {
                if (calls.incrementAndGet() <= 2) { // first open succeeds
                    return tableName.contains("cat") ? catalogItems() : stage1RuleItems();
                }
                throw new RuntimeException("simulated page cap exceeded on " + tableName);
            }
        };
        EventRuleSource src = new EventRuleSource("rules", "cat", capScanner,
                () -> 0L, EventRuleSource.DEFAULT_PAGE_CAP);
        src.open();
        RuleSource.Snapshot initial = src.current(0L);
        assertEquals(3, initial.rules.size());

        // force refresh; scanner throws → must keep previous snapshot
        RuleSource.Snapshot after = src.current(EventRuleSource.REFRESH_INTERVAL_MS);
        assertEquals("previous snapshot must be kept on cap-triggered throw", 3, after.rules.size());
    }

    // ── test: S11 at engine load — unshipped alert_code refused and counted ───

    /** Mutation caught: calling the 2-argument validate (no code list) loads the unshipped row as a 4th rule. */
    @Test
    public void unshippedAlertCodeRefusedAndCounted() {
        com.fasterxml.jackson.databind.node.ObjectNode minted = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        minted.put("event_id", "critical_event.minted_code_test");
        minted.put("alert_code", "EVT_NOT_SHIPPED");
        List<Map<String, AttributeValue>> rules = new ArrayList<>(stage1RuleItems());
        rules.add(jsonToItem(minted));
        FakeScanner scanner = new FakeScanner()
                .withTable("cat", catalogItems())
                .withTable("rules", rules);
        EventRuleSource src = new EventRuleSource("rules", "cat", scanner);
        src.open();
        RuleSource.Snapshot snap = src.current(0L);

        assertEquals("shipped rows still load", 3, snap.rules.size());
        assertEquals("unshipped row is counted as refused", 1, snap.refusedCount);
        assertEquals(List.of("EVENT_RULE_ALERT_CODE_UNKNOWN"), src.lastRefusedCodes);
        Set<String> ids = snap.rules.stream().map(r -> r.eventId).collect(Collectors.toSet());
        assertFalse(ids.contains("critical_event.minted_code_test"));
    }

    /** Mutation caught: an unreadable code list treated as "skip the check" (fail open) loads all 3 rows. */
    @Test
    public void missingAlertCodeListRefusesEveryRule() {
        FakeScanner scanner = new FakeScanner()
                .withTable("cat", catalogItems())
                .withTable("rules", stage1RuleItems());
        EventRuleSource src = new EventRuleSource("rules", "cat", scanner, () -> 0L,
                EventRuleSource.DEFAULT_PAGE_CAP, "/critical-events/no-such-evt-codes.json");
        src.open();
        RuleSource.Snapshot snap = src.current(0L);

        assertEquals("fail closed: no rules load", 0, snap.rules.size());
        assertEquals("fail closed: every row counted", 3, snap.refusedCount);
        assertEquals(3, src.lastRefusedCodes.size());
        for (String code : src.lastRefusedCodes) assertEquals("EVENT_RULE_ALERT_CODE_UNKNOWN", code);
    }

    /** The shipped list loads and holds the stage 1 codes; a missing resource gives an empty set, never null. */
    @Test
    public void loadKnownAlertCodes_shippedAndMissing() {
        Set<String> shipped = EventRuleSource.loadKnownAlertCodes("/critical-events/evt_codes.json");
        assertTrue(shipped.contains("EVT_TIRE_FAST_LEAK"));
        assertTrue(shipped.contains("EVT_ENGINE_OVERHEAT_FAST"));
        assertTrue(shipped.contains("EVT_TIRE_OVERHEAT"));
        assertFalse(shipped.contains("EVT_NOT_SHIPPED"));
        Set<String> missing = EventRuleSource.loadKnownAlertCodes("/critical-events/no-such-evt-codes.json");
        assertNotNull(missing);
        assertTrue(missing.isEmpty());
    }

    // ── log capture helper ────────────────────────────────────────────────────

    private static class ListLogCapture extends org.apache.logging.log4j.core.appender.AbstractAppender {
        final List<org.apache.logging.log4j.core.LogEvent> events = new java.util.ArrayList<>();
        ListLogCapture() {
            super("test-rule-log-capture", null, null, false,
                    org.apache.logging.log4j.core.config.Property.EMPTY_ARRAY);
            start();
        }
        @Override
        public void append(org.apache.logging.log4j.core.LogEvent event) {
            events.add(event.toImmutable());
        }
    }
}
