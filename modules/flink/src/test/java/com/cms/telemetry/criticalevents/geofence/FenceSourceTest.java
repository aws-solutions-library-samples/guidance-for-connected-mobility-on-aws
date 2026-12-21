// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import com.cms.telemetry.criticalevents.EventRuleSource;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.ScanRequest;
import software.amazon.awssdk.services.dynamodb.model.ScanResponse;

import java.lang.reflect.Proxy;
import java.util.*;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executor;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.stream.Collectors;

import static com.cms.telemetry.criticalevents.geofence.FenceFixtures.*;
import static org.junit.Assert.*;

/**
 * Tests for {@link FenceSource} and {@link FenceRow#parse} (spec D2, D3, D5; T2.2 → T3.1).
 *
 * <p>No AWS calls: DynamoDB is a fake scanner or a {@link Proxy}. Mutations these catch:
 * <ol>
 *   <li>"one page only" → {@link #scanAllFollowsLastEvaluatedKeyAcrossThreePages}</li>
 *   <li>"drop the name check" (T3.1's named mutation) → {@link #badNamesRefusedAndCounted}</li>
 *   <li>"failed scan clears the snapshot" → {@link #failedScanKeepsLastGoodSnapshotAndCountsStale}</li>
 *   <li>"keep a partial snapshot over the cap" → {@link #moreThan10000RowsRefusedWhole}</li>
 * </ol>
 */
public class FenceSourceTest {

    static final class FakeScanner implements EventRuleSource.TableScanner {
        private static final long serialVersionUID = 1L;
        final List<List<Map<String, AttributeValue>>> pages = new ArrayList<>();  // one entry per scan call
        int calls;

        FakeScanner then(List<Map<String, AttributeValue>> rows) { pages.add(rows); return this; }
        FakeScanner thenThrow() { pages.add(null); return this; }

        @Override
        public List<Map<String, AttributeValue>> scanAll(String tableName) {
            assertEquals("fences", tableName);
            List<Map<String, AttributeValue>> rows = pages.get(Math.min(calls, pages.size() - 1));
            calls++;
            if (rows == null) throw new RuntimeException("FakeScanner: scan failed");
            return rows;
        }
    }

    private static FenceSource source(FakeScanner scanner) {
        return new FenceSource("fences", scanner, bounds());
    }

    private static List<String> ids(List<FenceRow> rows) {
        return rows.stream().map(r -> r.geofenceId).collect(Collectors.toList());
    }

    private static List<Map<String, AttributeValue>> threeScopes() {
        return List.of(
                allItem("gf-a1", "2026-12-01T00:00:00+00:00"),
                fleetItem("gf-f1", "F1", "2026-12-02T00:00:00+00:00"),
                circleItem("gf-v1", "V1", "2026-12-03T00:00:00+00:00"));
    }

    private static Map<String, AttributeValue> named(String id, String name) {
        Map<String, AttributeValue> item = circleItem(id, "V1", "2026-12-01T00:00:00+00:00");
        item.put("name", s(name));
        return item;
    }

    private static FenceRefusal refusalFor(FenceSource.Snapshot snap, String geofenceId) {
        for (FenceRefusal r : snap.refusals) if (geofenceId.equals(r.geofenceId)) return r;
        fail("no refusal for " + geofenceId + " in " + snap.refusals.size() + " refusals");
        return null;
    }

    // ── constants ─────────────────────────────────────────────────────────────

    @Test
    public void constants() {
        assertEquals(60_000L, FenceSource.REFRESH_INTERVAL_MS);
        assertEquals(600_000L, FenceSource.STALE_LIMIT_MS);
        assertEquals(10_000, FenceSource.MAX_ROWS);
        assertEquals(50, FenceSource.MAX_FENCES_PER_CAR);
        assertEquals("fence list not loaded", FenceSource.NOT_RECEIVED_REASON);
        assertEquals("more than 50 fences", FenceSource.OVER_CAP_REASON);
    }

    // ── pagination ────────────────────────────────────────────────────────────

    @Test
    public void scanAllFollowsLastEvaluatedKeyAcrossThreePages() {
        Map<String, AttributeValue> keyP2 = Map.of("geofenceId", s("P2"));
        Map<String, AttributeValue> keyP3 = Map.of("geofenceId", s("P3"));
        AtomicInteger calls = new AtomicInteger();
        DynamoDbClient fake = (DynamoDbClient) Proxy.newProxyInstance(
                DynamoDbClient.class.getClassLoader(), new Class[]{DynamoDbClient.class},
                (proxy, method, args) -> {
                    if ("serviceName".equals(method.getName())) return "dynamodb";
                    if ("close".equals(method.getName())) return null;
                    if (!"scan".equals(method.getName()))
                        throw new UnsupportedOperationException("FakeDdb: " + method.getName());
                    if (calls.incrementAndGet() > 100) throw new RuntimeException("FakeDdb: loop guard");
                    ScanRequest req = (ScanRequest) args[0];
                    assertEquals("fences", req.tableName());
                    Map<String, AttributeValue> start = req.exclusiveStartKey();
                    if (start == null || start.isEmpty())
                        return ScanResponse.builder().items(List.of(Map.of("geofenceId", s("a")))).lastEvaluatedKey(keyP2).build();
                    if ("P2".equals(start.get("geofenceId").s()))
                        return ScanResponse.builder().items(List.of(Map.of("geofenceId", s("b")))).lastEvaluatedKey(keyP3).build();
                    return ScanResponse.builder().items(List.of(Map.of("geofenceId", s("c")))).build();
                });

        List<Map<String, AttributeValue>> rows = FenceSource.scanAll(fake, "fences");

        assertEquals(3, rows.size());
        assertEquals("a", rows.get(0).get("geofenceId").s());
        assertEquals("b", rows.get(1).get("geofenceId").s());
        assertEquals("c", rows.get(2).get("geofenceId").s());
        assertEquals(3, calls.get());
    }

    // ── three indexes and the per-car lookup ──────────────────────────────────

    @Test
    public void threeIndexesByVehicleFleetAndAll() {
        FenceSource src = source(new FakeScanner().then(threeScopes()));
        src.open(0L);
        FenceSource.Snapshot snap = src.current(0L);

        assertEquals(3, snap.size());
        assertEquals(List.of("gf-v1"), ids(snap.byVehicle("V1")));
        assertEquals(List.of("gf-f1"), ids(snap.byFleet("F1")));
        assertEquals(List.of("gf-a1"), ids(snap.all()));
        assertEquals(List.of(), ids(snap.byVehicle("V2")));
        assertEquals(List.of(), ids(snap.byFleet("F2")));
        assertEquals(FenceRow.Scope.FLEET, snap.byFleet("F1").get(0).scope);
        assertEquals(0L, snap.loadedAtMs);
    }

    @Test
    public void lookupUnionsCarFleetAndAllOldestFirst() {
        FenceSource src = source(new FakeScanner().then(threeScopes()));
        src.open(0L);
        FenceSource.Snapshot snap = src.current(0L);

        FenceSource.Lookup l = snap.lookup("V1", "F1");
        assertEquals(List.of("gf-a1", "gf-f1", "gf-v1"), ids(l.fences));
        assertEquals(List.of(), l.notApplicable);
        assertEquals(List.of("gf-a1"), ids(snap.lookup("V2", "F2").fences));
        assertEquals(List.of("gf-a1", "gf-v1"), ids(snap.lookup("V1", null).fences));
    }

    @Test
    public void onlySchema2ActiveRowsLoadedOthersSkippedSilently() {
        Map<String, AttributeValue> legacy = circleItem("gf-old", "V1", "2026-09-26T00:00:00+00:00");
        legacy.remove("schemaVersion");
        Map<String, AttributeValue> inactive = circleItem("gf-off", "V1", "2026-12-01T00:00:00+00:00");
        inactive.put("active", b(false));
        List<Map<String, AttributeValue>> rows = new ArrayList<>(threeScopes());
        rows.add(legacy);
        rows.add(inactive);

        FenceSource src = source(new FakeScanner().then(rows));
        src.open(0L);
        FenceSource.Snapshot snap = src.current(0L);

        assertEquals(3, snap.size());
        assertEquals(List.of("gf-v1"), ids(snap.byVehicle("V1")));
        assertEquals(0, snap.refusedRuleCount);
        assertEquals(0, snap.refusals.size());
    }

    // ── refresh interval, stale, NOT_RECEIVED ─────────────────────────────────

    @Test
    public void refreshEvery60sNotBefore() {
        FakeScanner scanner = new FakeScanner().then(threeScopes());
        FenceSource src = source(scanner);
        src.open(0L);
        assertEquals(1, scanner.calls);
        src.current(59_999L);
        assertEquals("no rescan inside 60 s", 1, scanner.calls);
        src.current(60_000L);
        assertEquals("rescan at 60 s", 2, scanner.calls);
    }

    @Test
    public void failedScanKeepsLastGoodSnapshotAndCountsStale() {
        FakeScanner scanner = new FakeScanner().then(threeScopes()).thenThrow();
        FenceSource src = source(scanner);
        src.open(0L);

        FenceSource.Snapshot snap = src.current(60_000L);
        assertEquals("last good snapshot kept", 3, snap.size());
        assertEquals(0L, snap.loadedAtMs);
        assertEquals(1L, src.staleCount());

        src.current(60_001L);
        assertEquals("failed attempt advances the interval", 2, scanner.calls);
        src.current(120_000L);
        assertEquals(2L, src.staleCount());
    }

    @Test
    public void tenMinutesStaleReportsNotReceived() {
        FakeScanner scanner = new FakeScanner().then(threeScopes()).thenThrow();
        FenceSource src = source(scanner);
        src.open(0L);
        for (long t = 60_000L; t <= 600_000L; t += 60_000L) src.current(t);

        assertEquals(FenceSource.Status.LOADED, src.status(599_999L));
        assertEquals(FenceSource.Status.NOT_RECEIVED, src.status(600_000L));
        assertEquals("stale snapshot still served", 3, src.current(600_000L).size());
    }

    @Test
    public void recoversToLoadedAfterAGoodScan() {
        FakeScanner scanner = new FakeScanner().then(threeScopes()).thenThrow().thenThrow().then(threeScopes());
        FenceSource src = source(scanner);
        src.open(0L);
        src.current(600_000L);   // fails
        src.current(660_000L);   // fails
        assertEquals(FenceSource.Status.NOT_RECEIVED, src.status(660_000L));
        src.current(720_000L);   // succeeds
        assertEquals(FenceSource.Status.LOADED, src.status(720_000L));
        assertEquals(720_000L, src.current(720_000L).loadedAtMs);
    }

    @Test
    public void neverLoadedIsNotReceivedAndEmptyNotNull() {
        FenceSource src = source(new FakeScanner().thenThrow());
        src.open(0L);   // must not throw
        FenceSource.Snapshot snap = src.current(0L);
        assertNotNull(snap);
        assertEquals(0, snap.size());
        assertEquals(-1L, snap.loadedAtMs);
        assertEquals(FenceSource.Status.NOT_RECEIVED, src.status(0L));
        assertEquals(1L, src.staleCount());
    }

    // ── 10 000 row cap ────────────────────────────────────────────────────────

    private static List<Map<String, AttributeValue>> manyRows(int n) {
        List<Map<String, AttributeValue>> rows = new ArrayList<>(n);
        for (int i = 0; i < n; i++) rows.add(circleItem("gf-" + i, "V" + i, "2026-12-01T00:00:00+00:00"));
        return rows;
    }

    @Test
    public void exactly10000RowsAccepted() {
        FenceSource src = source(new FakeScanner().then(manyRows(10_000)));
        src.open(0L);
        assertEquals(10_000, src.current(0L).size());
        assertEquals(0L, src.overCapCount());
    }

    @Test
    public void moreThan10000RowsRefusedWhole() {
        FenceSource src = source(new FakeScanner().then(threeScopes()).then(manyRows(10_001)));
        src.open(0L);
        FenceSource.Snapshot snap = src.current(60_000L);
        assertEquals("over-cap load refused whole; previous kept", 3, snap.size());
        assertEquals(List.of("gf-v1"), ids(snap.byVehicle("V1")));
        assertEquals(List.of(), ids(snap.byVehicle("V0")));
        assertEquals(1L, src.overCapCount());
    }

    // ── refusals: names, rule bounds, geometry, timezone ──────────────────────

    @Test
    public void badNamesRefusedAndCounted() {
        String fortyOne = "abcdefghijabcdefghijabcdefghijabcdefghijk";
        assertEquals(41, fortyOne.length());
        List<Map<String, AttributeValue>> rows = List.of(
                named("gf-b1", "<script>"),
                named("gf-b2", "see https://example.com"),
                named("gf-b3", "   "),
                named("gf-b4", fortyOne),
                named("gf-b5", "{fence}"),
                named("gf-b6", "Depot\u0007"),
                named("gf-b7", "Depot\u202E"),          // right-to-left override (Cf)
                named("gf-b8", "Dep\u200Bot"),          // zero-width space (Cf)
                named("gf-b9", "Depot\uD83D"),          // lone high surrogate
                named("gf-b10", "Depot \uD83D\uDE97"));  // emoji (astral, surrogate pair)
        FenceSource src = source(new FakeScanner().then(rows));
        src.open(0L);
        FenceSource.Snapshot snap = src.current(0L);

        assertEquals(0, snap.size());
        assertEquals("each refused fence counts its one rule", 10, snap.refusedRuleCount);
        for (String id : List.of("gf-b1", "gf-b2", "gf-b3", "gf-b4", "gf-b5", "gf-b6",
                "gf-b7", "gf-b8", "gf-b9", "gf-b10")) {
            FenceRefusal r = refusalFor(snap, id);
            assertNull("whole fence refused", r.ruleType);
            assertTrue(id + ": " + r.reason, r.reason.contains("name"));
        }
    }

    @Test
    public void lineSeparatorsAndPrivateUseNamesRefusedAndCounted() {
        List<Map<String, AttributeValue>> rows = List.of(
                named("gf-z1", "Depot\u2028Call 555 now"),  // line separator (Zl)
                named("gf-z2", "Depot\u2029Call 555 now"),  // paragraph separator (Zp)
                named("gf-z3", "Depot\uE000"));             // private use (Co)
        FenceSource src = source(new FakeScanner().then(rows));
        src.open(0L);
        FenceSource.Snapshot snap = src.current(0L);

        assertEquals(0, snap.size());
        assertEquals(3, snap.refusedRuleCount);
        for (String id : List.of("gf-z1", "gf-z2", "gf-z3")) {
            FenceRefusal r = refusalFor(snap, id);
            assertNull("whole fence refused", r.ruleType);
            assertTrue(id + ": " + r.reason, r.reason.contains("name"));
        }
    }

    @Test
    public void refusalTextEscapesControlCharactersAndIsCapped() {
        // a forged second log line in the id, and a raw days value carrying a newline and an ANSI escape
        String longId = "gf-" + "x".repeat(100) + "\nFORGED WARN line";
        FenceRefusal r = new FenceRefusal(longId, "speeding",
                "active_hours day must be MON..SUN, got MO\nN\r\u001b[31m");
        String s = r.toString();
        for (int k = 0; k < s.length(); k++) {
            assertFalse("raw control char at " + k + ": " + s, Character.isISOControl(s.charAt(k)));
        }
        assertTrue("newline shown escaped: " + s, s.contains("MO\\nN"));
        assertFalse("long id capped: " + s, s.contains("FORGED"));
        assertTrue("id capped at 64 chars: " + s, s.startsWith("gf-" + "x".repeat(61) + "..."));
        assertTrue("reason kept: " + s, s.contains("active_hours day must be MON..SUN, got MO"));
        assertTrue("whole line bounded: " + s.length(), s.length() <= 3 * 67 + 3);
        assertEquals("plain text unchanged", "gf-a1/speeding: limit out of bounds",
                new FenceRefusal("gf-a1", "speeding", "limit out of bounds").toString());
    }

    @Test
    public void fortyCharNameAcceptedAndNamesTrimmed() {
        String forty = "abcdefghijabcdefghijabcdefghijabcdefghij";
        List<Map<String, AttributeValue>> rows = List.of(named("gf-n1", forty), named("gf-n2", "  North Depot  "));
        FenceSource src = source(new FakeScanner().then(rows));
        src.open(0L);
        FenceSource.Snapshot snap = src.current(0L);

        assertEquals(2, snap.size());
        Map<String, String> names = snap.byVehicle("V1").stream()
                .collect(Collectors.toMap(r -> r.geofenceId, r -> r.name));
        assertEquals(forty, names.get("gf-n1"));
        assertEquals("North Depot", names.get("gf-n2"));
    }

    @Test
    public void badGeofenceIdRefused() {
        Map<String, AttributeValue> item = circleItem("gf#1", "V1", "2026-12-01T00:00:00+00:00");
        FenceRow.ParseResult res = FenceRow.parse(item, bounds());
        assertNull(res.row);
        assertEquals(1, res.refusals.size());
        assertTrue(res.refusals.get(0).reason, res.refusals.get(0).reason.contains("geofenceId"));

        FenceRow.ParseResult at = FenceRow.parse(circleItem("gf@1", "V1", "2026-12-01T00:00:00+00:00"), bounds());
        assertNull("'@' is the episode-subject separator (D4)", at.row);
    }

    @Test
    public void outOfBoundsRuleRefusedFenceKeepsItsGoodRules() {
        Map<String, AttributeValue> item = circleItem("gf-r1", "V1", "2026-12-01T00:00:00+00:00");
        item.put("rules", l(List.of(
                rule("enter"),
                ruleWith("dwell", "minutes", "4"),
                ruleWith("speed", "limit_kph", "131"))));
        Map<String, AttributeValue> edges = circleItem("gf-r2", "V1", "2026-12-02T00:00:00+00:00");
        edges.put("rules", l(List.of(
                ruleWith("dwell", "minutes", "5"),
                ruleWith("speed", "limit_kph", "130"))));
        Map<String, AttributeValue> over = circleItem("gf-r3", "V1", "2026-12-03T00:00:00+00:00");
        over.put("rules", l(List.of(rule("exit"), ruleWith("dwell", "minutes", "1441"), rule("teleport"))));

        FenceSource src = source(new FakeScanner().then(List.of(item, edges, over)));
        src.open(0L);
        FenceSource.Snapshot snap = src.current(0L);

        assertEquals(3, snap.size());
        assertEquals(4, snap.refusedRuleCount);
        Map<String, List<String>> types = snap.byVehicle("V1").stream().collect(Collectors.toMap(
                r -> r.geofenceId, r -> r.rules.stream().map(x -> x.type).collect(Collectors.toList())));
        assertEquals(List.of("enter"), types.get("gf-r1"));
        assertEquals(List.of("dwell", "speed"), types.get("gf-r2"));
        assertEquals(List.of("exit"), types.get("gf-r3"));

        Set<String> reasons = snap.refusals.stream()
                .map(r -> r.geofenceId + "/" + r.ruleType + ": " + r.reason).collect(Collectors.toSet());
        assertTrue(reasons.toString(), reasons.contains("gf-r1/dwell: minutes out of bounds"));
        assertTrue(reasons.toString(), reasons.contains("gf-r1/speed: limit_kph out of bounds"));
        assertTrue(reasons.toString(), reasons.contains("gf-r3/dwell: minutes out of bounds"));
        assertTrue(reasons.toString(), reasons.contains("gf-r3/teleport: unknown rule type"));
    }

    @Test
    public void missingRequiredParameterRefused() {
        Map<String, AttributeValue> item = circleItem("gf-m1", "V1", "2026-12-01T00:00:00+00:00");
        item.put("rules", l(List.of(rule("exit"), rule("dwell"))));
        FenceRow.ParseResult res = FenceRow.parse(item, bounds());
        assertNotNull(res.row);
        assertEquals(1, res.row.rules.size());
        assertEquals("dwell", res.refusals.get(0).ruleType);
        assertEquals("minutes out of bounds", res.refusals.get(0).reason);
    }

    @Test
    public void selfIntersectingPolygonRowRefused() {
        Map<String, AttributeValue> bowtie = polygonItem("gf-p1", "V1",
                new double[][]{{0, 0}, {1, 1}, {1, 0}, {0, 1}});
        FenceSource src = source(new FakeScanner().then(List.of(bowtie)));
        src.open(0L);
        FenceSource.Snapshot snap = src.current(0L);
        assertEquals(0, snap.size());
        assertTrue(refusalFor(snap, "gf-p1").reason.contains("self-intersect"));
    }

    @Test
    public void polygonRowParsed() {
        Map<String, AttributeValue> sq = polygonItem("gf-p2", "V1",
                new double[][]{{0, 0}, {0, 1}, {1, 1}, {1, 0}});
        FenceRow.ParseResult res = FenceRow.parse(sq, bounds());
        assertNotNull(res.row);
        assertEquals(FenceGeometry.Shape.POLYGON, res.row.geometry.shape());
        assertTrue(res.row.geometry.contains(0.5, 0.5));
        assertEquals(1L, res.row.version);
        assertEquals(1796083200000L, res.row.createdAtMs);   // 2026-12-01T00:00:00Z
    }

    @Test
    public void activeHoursWithoutTimezoneRefused() {
        Map<String, AttributeValue> item = circleItem("gf-t1", "V1", "2026-12-01T00:00:00+00:00");
        item.put("rules", l(List.of(ruleWithHours("exit", List.of("MON"), "20:00", "06:00"))));
        FenceRow.ParseResult none = FenceRow.parse(item, bounds());
        assertNull(none.row);
        assertTrue(none.refusals.get(0).reason, none.refusals.get(0).reason.contains("timezone"));

        item.put("timezone", s("Mars/Olympus_Mons"));
        FenceRow.ParseResult bad = FenceRow.parse(item, bounds());
        assertNull(bad.row);
        assertTrue(bad.refusals.get(0).reason.contains("timezone"));

        item.put("timezone", s("Europe/London"));
        FenceRow.ParseResult ok = FenceRow.parse(item, bounds());
        assertNotNull(ok.row);
        assertEquals("20:00-06:00", ok.row.rules.get(0).activeHours.label());
    }

    // ── more than 50 fences per car ───────────────────────────────────────────

    @Test
    public void moreThan50FencesPerCarOldest50KeptRestNotApplicable() {
        List<Map<String, AttributeValue>> rows = new ArrayList<>();
        for (int i = 0; i < 52; i++) {
            // createdAt increases with i: gf-c00 oldest, gf-c51 newest
            rows.add(circleItem(String.format("gf-c%02d", i), "V1",
                    String.format("2026-12-01T00:%02d:00+00:00", i)));
        }
        Collections.reverse(rows);   // scan order must not matter
        FenceSource src = source(new FakeScanner().then(rows));
        src.open(0L);

        FenceSource.Lookup l = src.current(0L).lookup("V1", null);
        assertEquals(50, l.fences.size());
        assertEquals("gf-c00", l.fences.get(0).geofenceId);
        assertEquals("gf-c49", l.fences.get(49).geofenceId);
        assertEquals(List.of("gf-c50", "gf-c51"), l.notApplicable);
    }

    // ── review cycle 1: W1 empty bounds, schemaVersion 1/3, duplicate and zero rules ──

    @Test
    public void emptyBoundsRefuseTheFirstLoadNotLoaded() {
        FakeScanner scanner = new FakeScanner().then(threeScopes());
        FenceSource src = new FenceSource("fences", scanner, new FenceRuleBounds(Map.of()));
        src.open(0L);
        FenceSource.Snapshot snap = src.current(0L);
        assertEquals("never loaded: not LOADED", FenceSource.Status.NOT_RECEIVED, src.status(0L));
        assertEquals(0, snap.size());
        assertEquals(-1L, snap.loadedAtMs);
        assertEquals(1L, src.staleCount());
    }

    @Test
    public void nullBoundsRefuseEveryLoadAndStayNotLoaded() {
        FenceSource src = new FenceSource("fences", new FakeScanner().then(threeScopes()), null);
        src.open(0L);
        src.current(60_000L);
        assertEquals(FenceSource.Status.NOT_RECEIVED, src.status(60_000L));
        assertEquals("snapshot unchanged (empty)", 0, src.current(60_000L).size());
        assertEquals(-1L, src.current(60_000L).loadedAtMs);
        assertEquals(2L, src.staleCount());
    }

    @Test
    public void schemaVersion1And3RowsSkipped() {
        Map<String, AttributeValue> v1 = circleItem("gf-s1", "V1", "2026-12-01T00:00:00+00:00");
        v1.put("schemaVersion", n("1"));
        Map<String, AttributeValue> v3 = circleItem("gf-s3", "V1", "2026-12-02T00:00:00+00:00");
        v3.put("schemaVersion", n("3"));
        Map<String, AttributeValue> v2 = circleItem("gf-s2", "V1", "2026-12-03T00:00:00+00:00");
        FenceSource src = source(new FakeScanner().then(List.of(v1, v3, v2)));
        src.open(0L);
        FenceSource.Snapshot snap = src.current(0L);
        assertEquals(List.of("gf-s2"), ids(snap.byVehicle("V1")));
        assertEquals(0, snap.refusals.size());
    }

    @Test
    public void twoRulesOfTheSameTypeRefuseTheFence() {
        Map<String, AttributeValue> item = circleItem("gf-d1", "V1", "2026-12-01T00:00:00+00:00");
        item.put("rules", l(List.of(rule("enter"), ruleWith("dwell", "minutes", "10"), rule("enter"))));
        FenceRow.ParseResult res = FenceRow.parse(item, bounds());
        assertNull(res.row);
        assertEquals(1, res.refusals.size());
        assertNull("whole fence refused", res.refusals.get(0).ruleType);
        assertTrue(res.refusals.get(0).reason, res.refusals.get(0).reason.contains("duplicate rule"));
    }

    @Test
    public void fenceWithZeroRulesIsRefusedAndCounted() {
        Map<String, AttributeValue> item = circleItem("gf-z1", "V1", "2026-12-01T00:00:00+00:00");
        item.put("rules", l(List.of()));
        FenceSource src = source(new FakeScanner().then(List.of(item)));
        src.open(0L);
        FenceSource.Snapshot snap = src.current(0L);
        assertEquals(0, snap.size());
        assertNull(refusalFor(snap, "gf-z1").ruleType);
        assertEquals(1, snap.refusedRuleCount);
    }

    // ── F68.2: the reload off the record path ─────────────────────────────────

    /** Queues reloads; the test runs them (on its own thread) when it wants. */
    static final class ManualExecutor implements Executor {
        final ArrayDeque<Runnable> queued = new ArrayDeque<>();
        @Override public void execute(Runnable r) { queued.add(r); }
        void runAll() { while (!queued.isEmpty()) queued.poll().run(); }
    }

    private static Map<String, AttributeValue> catalogRow(String rule, String param, String min, String max) {
        Map<String, AttributeValue> r = new LinkedHashMap<>();
        r.put("event_id", s("critical_event.geofence_" + rule));
        r.put("kind", s("event"));
        r.put("family", s("geofence"));
        r.put("severity", s("info"));
        r.put("delivery", s("record"));
        r.put("addressee", s("fleet"));
        r.put("fence_rule", s(rule));
        Map<String, AttributeValue> pb = new LinkedHashMap<>();
        if (param != null) pb.put(param, m(Map.of("min", n(min), "max", n(max))));
        r.put("param_bounds", m(pb));
        r.put("enabled", b(true));
        return r;
    }

    private static List<Map<String, AttributeValue>> catalogRows() {
        return List.of(catalogRow("enter", null, null, null), catalogRow("exit", null, null, null),
                catalogRow("dwell", "minutes", "5", "1440"), catalogRow("speed", "limit_kph", "5", "130"));
    }

    /** Rules table → catalog rows; fences: first call {@code first}, later calls block until released. */
    static final class BlockingScanner implements EventRuleSource.TableScanner {
        private static final long serialVersionUID = 1L;
        final List<Map<String, AttributeValue>> first;
        final List<Map<String, AttributeValue>> later;
        final transient CountDownLatch entered = new CountDownLatch(1);
        final transient CountDownLatch release = new CountDownLatch(1);
        final AtomicInteger fenceScans = new AtomicInteger();
        volatile Thread laterThread;

        BlockingScanner(List<Map<String, AttributeValue>> first, List<Map<String, AttributeValue>> later) {
            this.first = first;
            this.later = later;
        }

        @Override
        public List<Map<String, AttributeValue>> scanAll(String tableName) {
            if ("rules".equals(tableName)) return catalogRows();
            if (fenceScans.incrementAndGet() == 1) return first;
            laterThread = Thread.currentThread();
            entered.countDown();
            try {
                // bounded, so an inline-load mutant fails on time instead of hanging the build
                if (!release.await(5, TimeUnit.SECONDS)) throw new RuntimeException("BlockingScanner: not released");
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                throw new RuntimeException(e);
            }
            return later;
        }
    }

    private static void awaitIdle(FenceSource src) throws InterruptedException {
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(5);
        while (src.reloadInFlight()) {
            if (System.nanoTime() > deadline) fail("reload still in flight after 5 s");
            Thread.sleep(2);
        }
    }

    @Test
    public void openLoadsSynchronouslyBeforeAnyRecord() {
        FakeScanner scanner = new FakeScanner().then(threeScopes());
        ManualExecutor ex = new ManualExecutor();
        FenceSource src = new FenceSource("fences", scanner, bounds(), ex);
        src.open(0L);
        assertEquals(1, scanner.calls);
        assertTrue("first load not handed to the executor", ex.queued.isEmpty());
        assertEquals(3, src.current(0L).size());
        assertEquals(FenceSource.Status.LOADED, src.status(0L));
    }

    @Test
    public void dueReloadRunsOnTheExecutorAndAtMostOneIsInFlight() {
        FakeScanner scanner = new FakeScanner().then(threeScopes())
                .then(List.of(circleItem("gf-new", "V9", "2026-12-04T00:00:00+00:00")));
        ManualExecutor ex = new ManualExecutor();
        FenceSource src = new FenceSource("fences", scanner, bounds(), ex);
        src.open(0L);

        FenceSource.Snapshot snap = src.current(60_000L);
        assertEquals("current() did not scan inline", 1, scanner.calls);
        assertEquals("last good snapshot returned", 3, snap.size());
        assertEquals(1, ex.queued.size());
        assertTrue(src.reloadInFlight());

        src.current(120_000L);
        src.current(180_000L);
        assertEquals("a due check while a load is in flight starts nothing", 1, ex.queued.size());
        assertEquals(1, scanner.calls);

        ex.runAll();
        assertEquals(2, scanner.calls);
        assertFalse(src.reloadInFlight());
        FenceSource.Snapshot after = src.current(180_001L);
        assertEquals(List.of("gf-new"), ids(after.byVehicle("V9")));
        assertEquals(60_000L, after.loadedAtMs);

        src.current(240_000L);
        assertEquals("slot freed: the next due check schedules", 1, ex.queued.size());
    }

    @Test
    public void unexpectedExceptionInALoadCountsStaleAndFreesTheSlot() {
        int[] calls = {0};
        EventRuleSource.TableScanner scanner = table -> {
            calls[0]++;
            if (calls[0] == 1) return threeScopes();
            if (calls[0] == 2) return null;   // NPE inside load(): not a scan failure
            return threeScopes();
        };
        ManualExecutor ex = new ManualExecutor();
        FenceSource src = new FenceSource("fences", scanner, bounds(), ex);
        src.open(0L);

        src.current(60_000L);
        ex.runAll();
        assertEquals(1L, src.staleCount());
        assertFalse("in-flight slot freed", src.reloadInFlight());
        assertEquals("last good snapshot kept", 0L, src.current(60_001L).loadedAtMs);
        assertEquals(3, src.current(60_001L).size());

        src.current(120_000L);
        assertEquals("reloads continue after the exception", 1, ex.queued.size());
        ex.runAll();
        assertEquals(3, calls[0]);
        assertEquals(120_000L, src.current(120_001L).loadedAtMs);
        assertEquals(FenceSource.Status.LOADED, src.status(120_001L));
    }

    @Test
    public void unexpectedExceptionInOpenCountsStaleAndDoesNotThrow() {
        EventRuleSource.TableScanner scanner = table -> null;
        FenceSource src = new FenceSource("fences", scanner, bounds(), new ManualExecutor());
        src.open(0L);
        assertEquals(1L, src.staleCount());
        assertEquals(FenceSource.Status.NOT_RECEIVED, src.status(0L));
        assertEquals(0, src.current(0L).size());
    }

    /** Review f68-2 c1 W1: a due load after an idle gap past STALE_LIMIT_MS runs on the record thread. */
    @Test
    public void aDueLoadAfterAnIdleGapRunsSynchronously() {
        FakeScanner scanner = new FakeScanner().then(threeScopes())
                .then(List.of(circleItem("gf-new", "V9", "2026-12-04T00:00:00+00:00")));
        ManualExecutor ex = new ManualExecutor();
        FenceSource src = new FenceSource("fences", scanner, bounds(), ex);
        src.open(0L);
        long after = FenceSource.STALE_LIMIT_MS;        // nothing reached this source for 10 min
        FenceSource.Snapshot snap = src.current(after);
        assertTrue("not handed to the executor", ex.queued.isEmpty());
        assertEquals(2, scanner.calls);
        assertEquals(List.of("gf-new"), ids(snap.byVehicle("V9")));
        assertEquals(FenceSource.Status.LOADED, src.status(after));
        assertFalse(src.reloadInFlight());
        src.current(after + 1);                          // not due: nothing scheduled, nothing scanned
        assertEquals(2, scanner.calls);
        assertTrue(ex.queued.isEmpty());
    }

    /** Security review f68-2 c1 W1: EMPTY is never fresh, whatever the clock (a small clock in a test included). */
    @Test
    public void theEmptySnapshotIsNeverFresh() {
        assertFalse(FenceSource.Snapshot.EMPTY.freshAt(0L));
        assertFalse(FenceSource.Snapshot.EMPTY.freshAt(-1L));
        assertFalse(FenceSource.Snapshot.EMPTY.freshAt(1_766_000_000_000L));
    }

    /** Review f68-2 c3 S2: after close() an idle-gap call loads nothing, on either thread. */
    @Test
    public void aClosedSourceNeverLoadsAfterAnIdleGap() throws Exception {
        FakeScanner scanner = new FakeScanner().then(threeScopes()).then(threeScopes());
        ManualExecutor ex = new ManualExecutor();
        FenceSource src = new FenceSource("fences", scanner, bounds(), ex);
        src.open(0L);
        src.close();
        src.current(FenceSource.STALE_LIMIT_MS);
        assertEquals("no sync load after close", 1, scanner.calls);
        ex.runAll();
        assertEquals("no async load after close", 1, scanner.calls);
    }

    /** Review f68-2 c2 W2 / S1: a list that keeps failing stays off the record thread, one reload per interval. */
    @Test
    public void aListThatKeepsFailingReloadsAsyncOncePerInterval() {
        int[] calls = {0};
        EventRuleSource.TableScanner scanner = table -> {
            calls[0]++;
            throw new RuntimeException("scan failed");
        };
        ManualExecutor ex = new ManualExecutor();
        FenceSource src = new FenceSource("fences", scanner, bounds(), ex);
        src.open(0L);
        for (long t = 0; t < FenceSource.REFRESH_INTERVAL_MS; t += 1_000L) src.current(t);
        assertEquals("open only", 1, calls[0]);
        for (long t = FenceSource.REFRESH_INTERVAL_MS; t < FenceSource.STALE_LIMIT_MS + 5 * FenceSource.REFRESH_INTERVAL_MS;
                t += 1_000L) {
            int before = calls[0];
            src.current(t);
            assertEquals("never on the record thread", before, calls[0]);
            ex.runAll();
        }
        assertEquals("one reload per interval", 1 + 14, src.staleCount());
        assertEquals(FenceSource.Status.NOT_RECEIVED, src.status(FenceSource.STALE_LIMIT_MS));
    }

    /** Review f68-2 c2 W1: the idle-gap load never runs beside an in-flight reload. */
    @Test
    public void anIdleGapLoadNeverRunsBesideAnInFlightReload() {
        FakeScanner scanner = new FakeScanner().then(threeScopes()).then(threeScopes());
        ManualExecutor ex = new ManualExecutor();
        FenceSource src = new FenceSource("fences", scanner, bounds(), ex);
        src.open(0L);
        src.current(FenceSource.REFRESH_INTERVAL_MS);                 // queued, not run (a slow reload)
        assertEquals(1, ex.queued.size());
        src.current(FenceSource.REFRESH_INTERVAL_MS + FenceSource.STALE_LIMIT_MS);
        assertEquals("no record-thread scan beside it", 1, scanner.calls);
        assertTrue(src.reloadInFlight());
        src.current(FenceSource.REFRESH_INTERVAL_MS + FenceSource.STALE_LIMIT_MS + FenceSource.REFRESH_INTERVAL_MS);
        assertEquals("still one in flight", 1, ex.queued.size());
        ex.runAll();
        assertEquals(2, scanner.calls);
        assertFalse(src.reloadInFlight());
    }

    /** Review f68-2 c2 S2: a VirtualMachineError propagates and still frees the slot. */
    @Test
    public void aVirtualMachineErrorPropagatesAndFreesTheSlot() {
        int[] calls = {0};
        EventRuleSource.TableScanner scanner = table -> {
            calls[0]++;
            if (calls[0] == 2) throw new StackOverflowError("deep");
            return threeScopes();
        };
        ManualExecutor ex = new ManualExecutor();
        FenceSource src = new FenceSource("fences", scanner, bounds(), ex);
        src.open(0L);
        src.current(60_000L);
        try {
            ex.runAll();
            fail("VirtualMachineError swallowed");
        } catch (StackOverflowError expected) {
            // rethrown
        }
        assertFalse(src.reloadInFlight());
    }

    /** Review f68-2 c1 S2: an Error in a reload counts stale and frees the slot. */
    @Test
    public void anErrorInAReloadCountsStaleAndFreesTheSlot() {
        int[] calls = {0};
        EventRuleSource.TableScanner scanner = table -> {
            calls[0]++;
            if (calls[0] == 2) throw new LinkageError("boom");
            return threeScopes();
        };
        ManualExecutor ex = new ManualExecutor();
        FenceSource src = new FenceSource("fences", scanner, bounds(), ex);
        src.open(0L);
        src.current(60_000L);
        ex.runAll();
        assertEquals(1L, src.staleCount());
        assertFalse(src.reloadInFlight());
        assertEquals(3, src.current(60_001L).size());
    }

    @Test
    public void boundsCatalogAndSnapshotPublishedTogether() throws Exception {
        BlockingScanner scanner = new BlockingScanner(threeScopes(),
                List.of(circleItem("gf-new", "V9", "2026-12-04T00:00:00+00:00")));
        FenceSource src = FenceSource.reloadingBounds("fences", scanner, "rules",
                r -> new Thread(r, "test-reload").start());
        src.open(0L);
        FenceRuleBounds b0 = src.bounds();
        FenceCatalog c0 = src.catalog();
        FenceSource.Snapshot s0 = src.current(0L);
        assertEquals(3, s0.size());

        src.current(60_000L);
        assertTrue("reload reached the fence scan", scanner.entered.await(5, TimeUnit.SECONDS));
        // the rules scan of this load has finished; nothing of it may be visible before its snapshot
        assertSame("old bounds while the load runs", b0, src.bounds());
        assertSame("old catalog while the load runs", c0, src.catalog());
        assertSame(s0, src.current(60_001L));

        scanner.release.countDown();
        awaitIdle(src);
        assertNotSame(b0, src.bounds());
        assertNotSame(c0, src.catalog());
        assertEquals(List.of("gf-new"), ids(src.current(60_002L).byVehicle("V9")));
    }

    private static List<Map<String, AttributeValue>> manyRows(String prefix, int n) {
        List<Map<String, AttributeValue>> rows = new ArrayList<>(n);
        for (int i = 0; i < n; i++) rows.add(circleItem(prefix + i, "V" + i, "2026-12-01T00:00:00+00:00"));
        return rows;
    }

    @Test
    public void productionReloadAt10000RowsNeverBlocksTheRecordThread() throws Exception {
        BlockingScanner scanner = new BlockingScanner(manyRows("gf-a", 10_000), manyRows("gf-b", 10_000));
        FenceSource src = FenceSource.reloadingBounds("fences", scanner, "rules");
        try {
            src.open(0L);
            assertEquals(10_000, src.current(0L).size());

            long t0 = System.nanoTime();
            FenceSource.Snapshot during = src.current(60_000L);
            long ms = TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - t0);
            assertTrue("current() took " + ms + " ms", ms < 50);
            assertTrue("reload reached the fence scan", scanner.entered.await(5, TimeUnit.SECONDS));
            for (int k = 1; k <= 5; k++) {
                t0 = System.nanoTime();
                during = src.current(60_000L + k * 60_000L);
                ms = TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - t0);
                assertTrue("current() while blocked took " + ms + " ms", ms < 50);
            }
            assertEquals("last good snapshot while blocked", 0L, during.loadedAtMs);
            assertEquals(1, during.byVehicle("V7").size());
            assertEquals("gf-a7", during.byVehicle("V7").get(0).geofenceId);
            assertEquals("one load in flight", 2, scanner.fenceScans.get());

            Thread loader = scanner.laterThread;
            assertEquals(FenceSource.RELOAD_THREAD_NAME, loader.getName());
            assertTrue("reload thread is a daemon", loader.isDaemon());

            scanner.release.countDown();
            awaitIdle(src);
            FenceSource.Snapshot after = src.current(60_001L);   // not due: no new reload
            assertEquals(10_000, after.size());
            assertEquals(60_000L, after.loadedAtMs);
            assertEquals("gf-b7", after.byVehicle("V7").get(0).geofenceId);

            src.close();
            loader.join(5_000);
            assertFalse("close() stops the reload thread", loader.isAlive());
            src.current(420_000L);   // after close: no throw, no reload
            assertFalse(src.reloadInFlight());
        } finally {
            src.close();
        }
    }
}
