package com.cms.telemetry;

import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.util.*;
import java.util.Locale;

import static org.junit.Assert.*;

/**
 * Red-phase tests for per-model {@code writeRowSyncId} behaviour on
 * {@link DynamoSyncStatusSink} (decisions 2026-12-03 16:00Z W2).
 *
 * <p>All tests that assert {@code syncIdByManifest} paths FAIL against the current
 * default delegation (which writes only the top-level {@code syncId}).
 * They must fail only on assertions, never on import or compile.
 *
 * <p>MUST 1 assertions resolve the UpdateItem's ExpressionAttributeNames map to its
 * <em>values</em> (the actual DynamoDB attribute names) rather than its keys (the
 * placeholder tokens like {@code #sid}).  This catches a mutant (N3) that writes the
 * submap path correctly but also writes the top-level {@code syncId} under a different
 * placeholder ({@code #top}) — which {@code !containsKey("#sid")} would miss.
 *
 * <p>Uses the same {@link DynamoSyncStatusSinkTest.FakeDynamo} style: assertions
 * read the {@link UpdateItemRequest} expression attribute names and values.
 */
public class DynamoSyncStatusSinkPerModelTest {

    // ─────────────────────────────────────────────────────────────────────────
    // Helpers
    // ─────────────────────────────────────────────────────────────────────────

    private static Map<String, AttributeValue> allRow(String campaignId) {
        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("campaignId", AttributeValue.fromS(campaignId));
        row.put("targetArn",  AttributeValue.fromS("all"));
        return row;
    }

    private static Map<String, AttributeValue> vehicleRow(String campaignId) {
        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("campaignId", AttributeValue.fromS(campaignId));
        row.put("targetArn",  AttributeValue.fromS("vehicle:VIN-MODEL-TEST"));
        return row;
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 1. `all` row, non-baseline base → UpdateItem writes syncIdByManifest
    //    submap path, NOT the top-level syncId or syncIdSince (resolved through
    //    ExpressionAttributeNames values, not keys).
    //
    //    FAILS: default delegates to 3-arg which writes top-level syncId.
    //    MUST catch N3: N3 writes submap correctly but also writes top-level
    //    syncId under placeholder #top (not #sid) — !containsKey("#sid") passes
    //    for N3, but !containsValue("syncId") fails it.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testAllRow_nonBaselineBase_writesSubmap_notTopLevel() {
        DynamoSyncStatusSinkTest.FakeDynamo fake = new DynamoSyncStatusSinkTest.FakeDynamo();
        // no baseline base any more (retire spec D4); azimuth is an ordinary base
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");

        sink.writeRowSyncId(allRow("cmp-all-01"), "meridian-azimuth-v1", "az@abc001", 1_000L);

        // Two-step: call[0] = init (if_not_exists), call[1] = nested write
        assertEquals("two UpdateItems must be issued (init + nested)", 2, fake.calls.size());
        // call[0]: init step — must set up the map, must NOT use a nested path
        UpdateItemRequest initReq = fake.calls.get(0);
        assertTrue("init call must reference syncIdByManifest",
                initReq.expressionAttributeNames().containsValue("syncIdByManifest"));
        assertTrue("init call must use if_not_exists",
                initReq.updateExpression().contains("if_not_exists"));
        assertFalse("init call must not use nested #m.#b",
                initReq.updateExpression().contains("#m.#b"));

        // call[1]: nested write — the main assertions (N3 guard)
        UpdateItemRequest req = fake.calls.get(1);

        // MUST 1a: the update expression must reference syncIdByManifest (submap written)
        assertTrue("UpdateItem must write syncIdByManifest submap",
                req.expressionAttributeNames().containsValue("syncIdByManifest"));

        // MUST 1b: resolve through EAN values — top-level "syncId" must NOT be a target
        // for a non-baseline `all` row (catches N3 which uses #top → "syncId").
        assertFalse("resolved: top-level syncId attribute must not be targeted for non-baseline all",
                req.expressionAttributeNames().containsValue("syncId"));

        // MUST 1c: resolve through EAN values — top-level "syncIdSince" must NOT be a target
        assertFalse("resolved: top-level syncIdSince attribute must not be targeted for non-baseline all",
                req.expressionAttributeNames().containsValue("syncIdSince"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 2. Two models on one `all` row → each call writes its own base path.
    //    Two-step: each model issues one init UpdateItem + one nested UpdateItem = 4 total.
    //    MUST 1 / MUST 3: catches mutant "single-step if_not_exists(#m, :fullmap)" which
    //    embeds the base in the whole-map value instead of using the nested path.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testAllRow_twoModels_separateSubmapPaths() {
        DynamoSyncStatusSinkTest.FakeDynamo fake = new DynamoSyncStatusSinkTest.FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        Map<String, AttributeValue> allRow = allRow("cmp-all-02");

        sink.writeRowSyncId(allRow, "meridian-azimuth-v1",  "az@abc001", 1_000L);
        sink.writeRowSyncId(allRow, "meridian-windrose-v1", "wr@abc001", 2_000L);

        // Two steps per model: [0]=azimuth-init, [1]=azimuth-nested,
        //                      [2]=windrose-init, [3]=windrose-nested
        assertEquals("four UpdateItem calls expected (init+nested per model)", 4, fake.calls.size());

        // ── azimuth ──
        UpdateItemRequest azInit   = fake.calls.get(0);
        UpdateItemRequest azNested = fake.calls.get(1);

        assertTrue("azimuth init call must use if_not_exists",
                azInit.updateExpression().contains("if_not_exists"));
        assertNotNull("azimuth init must carry :empty",
                azInit.expressionAttributeValues().get(":empty"));
        assertTrue("azimuth init :empty must be an empty map",
                azInit.expressionAttributeValues().get(":empty").m().isEmpty());

        assertTrue("azimuth nested call must write syncIdByManifest submap",
                azNested.expressionAttributeNames().containsValue("syncIdByManifest"));
        assertEquals("azimuth nested EAN #b must resolve to meridian-azimuth-v1",
                "meridian-azimuth-v1", azNested.expressionAttributeNames().get("#b"));
        assertEquals("azimuth nested syncId",
                "az@abc001", azNested.expressionAttributeValues().get(":bmap").m().get("syncId").s());
        assertFalse("azimuth nested must not target top-level syncId",
                azNested.expressionAttributeNames().containsValue("syncId"));

        // ── windrose ──
        UpdateItemRequest wrInit   = fake.calls.get(2);
        UpdateItemRequest wrNested = fake.calls.get(3);

        assertTrue("windrose init call must use if_not_exists",
                wrInit.updateExpression().contains("if_not_exists"));
        assertNotNull("windrose init must carry :empty",
                wrInit.expressionAttributeValues().get(":empty"));

        assertTrue("windrose nested call must write syncIdByManifest submap",
                wrNested.expressionAttributeNames().containsValue("syncIdByManifest"));
        assertEquals("windrose nested EAN #b must resolve to meridian-windrose-v1",
                "meridian-windrose-v1", wrNested.expressionAttributeNames().get("#b"));
        assertEquals("windrose nested syncId",
                "wr@abc001", wrNested.expressionAttributeValues().get(":bmap").m().get("syncId").s());
        assertFalse("windrose nested must not target top-level syncId",
                wrNested.expressionAttributeNames().containsValue("syncId"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 3. `all` row, same base, same syncId → no UpdateItem (no-op).
    //    FAILS: default reads top-level syncId (absent), writes first-time → 1 call.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testAllRow_sameBase_sameId_noOp() {
        DynamoSyncStatusSinkTest.FakeDynamo fake = new DynamoSyncStatusSinkTest.FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");

        // Row already carries the syncId for azimuth — simulate post-first-write state
        Map<String, AttributeValue> azEntry = new LinkedHashMap<>();
        azEntry.put("syncId", AttributeValue.fromS("az@abc001"));
        azEntry.put("since",  AttributeValue.fromN("1000"));
        Map<String, AttributeValue> sbm = new LinkedHashMap<>();
        sbm.put("meridian-azimuth-v1", AttributeValue.fromM(azEntry));
        Map<String, AttributeValue> allRow = allRow("cmp-all-03");
        allRow.put("syncIdByManifest", AttributeValue.fromM(sbm));

        // Write the same syncId again — must be a no-op
        sink.writeRowSyncId(allRow, "meridian-azimuth-v1", "az@abc001", 2_000L);

        assertEquals("no UpdateItem when syncId for base is unchanged", 0, fake.calls.size());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 4. `all` row, base that used to be the baseline (a retired base) → writes syncIdByManifest only;
    //    no top-level syncId/syncIdSince (retire spec D4: those are for vehicle: rows only).
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testAllRow_baselineBase_writesSubmapOnly() {
        DynamoSyncStatusSinkTest.FakeDynamo fake = new DynamoSyncStatusSinkTest.FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");

        sink.writeRowSyncId(allRow("cmp-all-04"), "retired-base-v1", "v3@abc001", 1_000L);

        // Two-step: call[0]=init, call[1]=nested
        assertEquals("two UpdateItems must be issued (init + nested)", 2, fake.calls.size());
        UpdateItemRequest req = fake.calls.get(1);

        assertTrue("must write syncIdByManifest submap",
                req.expressionAttributeNames().containsValue("syncIdByManifest"));
        assertFalse("resolved: top-level syncId must not be targeted on an all row",
                req.expressionAttributeNames().containsValue("syncId"));
        assertFalse("resolved: top-level syncIdSince must not be targeted on an all row",
                req.expressionAttributeNames().containsValue("syncIdSince"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 5. `vehicle:{vin}` row → always writes top-level syncId, regardless of base.
    //    Resolved through EAN values: "syncId" IS a target; "syncIdByManifest" is NOT.
    //    PASSES in red phase for the top-level assertion only (default delegates to
    //    3-arg which writes top-level syncId).
    //    Retained as a spec assertion to guard against per-model impl regressions.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testVehicleRow_anyBase_writesTopLevelSyncId() {
        DynamoSyncStatusSinkTest.FakeDynamo fake = new DynamoSyncStatusSinkTest.FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");

        sink.writeRowSyncId(vehicleRow("cmp-veh-01"), "meridian-azimuth-v1", "az@abc001", 1_000L);

        assertEquals("exactly one UpdateItem must be issued", 1, fake.calls.size());
        UpdateItemRequest req = fake.calls.get(0);

        // Vehicle row: top-level syncId must be written (resolved through EAN values)
        assertTrue("resolved: vehicle row must write top-level syncId attribute",
                req.expressionAttributeNames().containsValue("syncId"));
        assertEquals("syncId value must be az@abc001",
                "az@abc001", req.expressionAttributeValues().get(":sid").s());

        // Vehicle row: syncIdByManifest must NOT be written
        assertFalse("vehicle row must not write syncIdByManifest",
                req.expressionAttributeNames().containsValue("syncIdByManifest"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // retire spec D4 "`all` rows": top-level syncId is written for vehicle: rows only. The baseline
    // special case (the former baseline base also wrote #sid/#sis) is gone.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void allRow_writesNoTopLevelSyncId() {
        DynamoSyncStatusSinkTest.FakeDynamo fake = new DynamoSyncStatusSinkTest.FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");

        sink.writeRowSyncId(allRow("cmp-all-retire-01"), "retired-base-v1", "v3@abc001", 1_000L);

        assertFalse("at least one UpdateItem must be issued", fake.calls.isEmpty());
        UpdateItemRequest nested = fake.calls.get(fake.calls.size() - 1);
        assertTrue("all row must SET syncIdByManifest.#b; got: " + nested.updateExpression(),
                nested.updateExpression().contains("#m.#b")
                        && nested.expressionAttributeNames().containsValue("syncIdByManifest"));
        for (UpdateItemRequest req : fake.calls) {
            assertFalse("all row must not write top-level syncId; expr: " + req.updateExpression(),
                    req.expressionAttributeNames().containsValue("syncId")
                            || req.expressionAttributeNames().containsKey("#sid"));
            assertFalse("all row must not write top-level syncIdSince; expr: " + req.updateExpression(),
                    req.expressionAttributeNames().containsValue("syncIdSince"));
        }
    }

    @Test
    public void vehicleRow_stillWritesTopLevelSyncId() {
        DynamoSyncStatusSinkTest.FakeDynamo fake = new DynamoSyncStatusSinkTest.FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");

        sink.writeRowSyncId(vehicleRow("cmp-veh-retire-01"), "retired-base-v1", "v3@abc001", 1_000L);

        assertEquals("exactly one UpdateItem must be issued", 1, fake.calls.size());
        UpdateItemRequest req = fake.calls.get(0);
        assertTrue("vehicle row must write top-level syncId",
                req.expressionAttributeNames().containsValue("syncId"));
        assertEquals("v3@abc001", req.expressionAttributeValues().get(":sid").s());
        assertFalse("vehicle row must not write syncIdByManifest",
                req.expressionAttributeNames().containsValue("syncIdByManifest"));
    }

    /**
     * spec 2026-12-07-retire-cms-fleet-model ("manifestFallback ... no longer written"): neither status sink writes it, even when
     * the car's manifest context has no field for it. Covers DynamoSyncStatusSink (campaign row) and
     * VehicleCampaignStatusSink (status table item, the writer today).
     */
    @Test
    public void noManifestFallbackAttributeWritten() {
        CarManifestContext ctx = new CarManifestContext("MERIDIAN-AZIMUTH", "meridian-azimuth-v1@abc001");
        CheckinReconciler.CarState state =
                new CheckinReconciler.CarState(CheckinReconciler.Status.HEALTHY, "az@abc001", 1_000L, null);

        DynamoSyncStatusSinkTest.FakeDynamo rows = new DynamoSyncStatusSinkTest.FakeDynamo();
        DynamoSyncStatusSink rowSink = new DynamoSyncStatusSink(rows, "table");
        rowSink.writeCarStatus(allRow("cmp-all-fb-01"), "VIN-FB-1", state, 2_000L,
                Collections.emptyList(), Collections.emptyList(), ctx);
        rowSink.writeCarStatus(vehicleRow("cmp-veh-fb-01"), "VIN-MODEL-TEST", state, 2_000L,
                Collections.emptyList(), Collections.emptyList(), ctx);
        for (UpdateItemRequest req : rows.calls) {
            assertFalse("campaign row write must not name manifestFallback: " + req.updateExpression(),
                    req.expressionAttributeNames().containsValue("manifestFallback")
                            || String.valueOf(req.updateExpression()).contains("manifestFallback"));
        }

        VehicleCampaignStatusSinkTest.FakeDdb status = new VehicleCampaignStatusSinkTest.FakeDdb();
        VehicleCampaignStatusSink statusSink = new VehicleCampaignStatusSink(
                status, "status-table", campaignId -> true, () -> 1_000_000L, 30L * 24 * 3600);
        statusSink.writeCarStatus(allRow("cmp-all-fb-01"), "VIN-FB-1", state, 2_000L,
                Collections.emptyList(), Collections.emptyList(), ctx);
        assertTrue("status sink must write the item", status.totalWrites() > 0);
        for (Map<String, AttributeValue> item : status.puts) {
            assertFalse("status item must not carry manifestFallback: " + item.keySet(),
                    item.containsKey("manifestFallback"));
        }
        for (UpdateItemRequest req : status.updateItems) {
            assertFalse("status update must not name manifestFallback: " + req.updateExpression(),
                    req.expressionAttributeNames() != null
                            && req.expressionAttributeNames().containsValue("manifestFallback"));
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 6. `all` row, non-baseline base, row already has syncId → previousSyncIds
    //    entry must carry "base" = the manifest base (MUST 2).
    //    FAILS: current 3-arg delegate writes previousSyncIds without "base".
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testAllRow_previousSyncIds_entryCarriesBase() {
        DynamoSyncStatusSinkTest.FakeDynamo fake = new DynamoSyncStatusSinkTest.FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");

        // Row already has a syncIdByManifest entry for azimuth — the history path runs (sbm != null)
        Map<String, AttributeValue> azEntry = new LinkedHashMap<>();
        azEntry.put("syncId", AttributeValue.fromS("az@old001"));
        azEntry.put("since",  AttributeValue.fromN("500"));
        Map<String, AttributeValue> sbmMap = new LinkedHashMap<>();
        sbmMap.put("meridian-azimuth-v1", AttributeValue.fromM(azEntry));
        Map<String, AttributeValue> allRow = allRow("cmp-all-06");
        allRow.put("syncIdByManifest", AttributeValue.fromM(sbmMap));

        sink.writeRowSyncId(allRow, "meridian-azimuth-v1", "az@new001", 2_000L);

        assertEquals("exactly one UpdateItem must be issued", 1, fake.calls.size());
        UpdateItemRequest req = fake.calls.get(0);

        // The :pids value must be present (previousSyncIds path taken)
        AttributeValue pids = req.expressionAttributeValues().get(":pids");
        assertNotNull("previousSyncIds value (:pids) must be present", pids);
        assertFalse("previousSyncIds must have at least one entry", pids.l().isEmpty());

        // MUST 2: the first entry must carry "base" = the manifest base
        Map<String, AttributeValue> entry = pids.l().get(0).m();
        AttributeValue base = entry.get("base");
        assertNotNull("previousSyncIds entry must have a 'base' attribute", base);
        assertEquals("previousSyncIds entry 'base' must equal the manifest base",
                "meridian-azimuth-v1", base.s());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 7. MUST 1 (N5 fix): parse the SET expression directly — no top-level
    //    "syncId" or "syncIdSince" target for a non-baseline `all` row.
    //
    //    N5 writes `syncId = :sid` literally (no placeholder) for non-baseline,
    //    so ExpressionAttributeNames never contains "syncId" as a value — the
    //    existing test 1 (containsValue checks) passes N5.  Parsing the update
    //    expression itself catches the literal target.
    //
    //    MUST fail N5.  Passes on a correct impl that writes only #m.#b and
    //    (optionally) #pids for non-baseline — no top-level syncId/syncIdSince.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testAllRow_nonBaselineBase_setExpressionHasNoTopLevelSyncId_N5() {
        DynamoSyncStatusSinkTest.FakeDynamo fake = new DynamoSyncStatusSinkTest.FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");

        sink.writeRowSyncId(allRow("cmp-must1-n5"), "meridian-azimuth-v1", "az@abc001", 1_000L);

        // Two-step: call[0]=init, call[1]=nested write
        assertEquals("two UpdateItems must be issued (init + nested)", 2, fake.calls.size());
        // N5 guard applies to the nested write (call[1])
        UpdateItemRequest req = fake.calls.get(1);

        Map<String, String> ean = req.expressionAttributeNames() != null
                ? req.expressionAttributeNames() : Collections.emptyMap();

        List<String> topLevelTargets = parseSetTopLevelTargets(req.updateExpression(), ean);

        for (String resolved : topLevelTargets) {
            assertFalse(
                "SET expression must not target top-level 'syncId' for non-baseline all row; "
                + "resolved target: '" + resolved + "' (from updateExpression: "
                + req.updateExpression() + ")",
                "syncId".equals(resolved));
            assertFalse(
                "SET expression must not target top-level 'syncIdSince' for non-baseline all row; "
                + "resolved target: '" + resolved + "'",
                "syncIdSince".equals(resolved));
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Helper: parse dot-free (top-level) SET targets, resolve #x through EAN.
    //
    // Splits on commas that are not inside parentheses (handles DynamoDB
    // functions like list_append(a, b) and if_not_exists(a, b)).
    // Keeps only targets with no dot (top-level attributes, not submaps).
    // Resolves a leading #token through expressionAttributeNames; a literal
    // name (no #) is returned as-is — this is exactly what catches N5's
    // `syncId = :sid` literal.
    // ─────────────────────────────────────────────────────────────────────────

    private static List<String> parseSetTopLevelTargets(String updateExpression,
                                                         Map<String, String> ean) {
        List<String> resolved = new ArrayList<>();
        if (updateExpression == null) return resolved;

        String upper = updateExpression.toUpperCase(Locale.ROOT);
        int setIdx = upper.indexOf("SET ");
        if (setIdx < 0) return resolved;
        int rmIdx = upper.indexOf(" REMOVE");
        String setClause = rmIdx >= 0
                ? updateExpression.substring(setIdx + 4, rmIdx)
                : updateExpression.substring(setIdx + 4);

        // Split on top-level commas (not inside parentheses)
        int depth = 0;
        int start = 0;
        List<String> assignments = new ArrayList<>();
        for (int i = 0; i < setClause.length(); i++) {
            char c = setClause.charAt(i);
            if (c == '(') depth++;
            else if (c == ')') depth--;
            else if (c == ',' && depth == 0) {
                assignments.add(setClause.substring(start, i).trim());
                start = i + 1;
            }
        }
        if (start < setClause.length()) {
            assignments.add(setClause.substring(start).trim());
        }

        for (String assignment : assignments) {
            int eq = assignment.indexOf('=');
            String lhs = (eq >= 0 ? assignment.substring(0, eq) : assignment).trim();
            // Only top-level (dot-free) targets
            if (lhs.contains(".")) continue;
            // Resolve placeholder or keep literal
            String attr = ean.getOrDefault(lhs, lhs);
            resolved.add(attr);
        }
        return resolved;
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 8. MUST 1 / C2: `all` row with no syncIdByManifest → two-step write.
    //    StatefulFakeTable simulates real DynamoDB:
    //      – if_not_exists(#m, :empty): creates the map if absent, no-op if present.
    //      – #m.#b = :bmap: applies nested write; throws ValidationException if #m absent.
    //    Two UpdateItems: call[0]=init (if_not_exists), call[1]=nested (success, map exists).
    //    Overall result must be true.
    //
    //    Mutant (MUST 3: "skip step 1, nested SET only"): removes init step → stateful fake
    //    throws ValidationException for the nested write (map absent) → doUpdate returns
    //    false → writeRowSyncId returns false → assertTrue(ok) FAILS.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testAllRow_noSyncIdByManifest_twoStepWriteSucceeds_C2() {
        StatefulFakeTable tbl = new StatefulFakeTable();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(tbl, "table");
        Map<String, AttributeValue> allRow = allRow("cmp-c2-01");
        // No syncIdByManifest in the row

        boolean ok = sink.writeRowSyncId(allRow, "meridian-azimuth-v1", "az@abc001", 1_000L);

        assertTrue("two-step write must succeed even when syncIdByManifest is absent on the row", ok);
        assertEquals("exactly two UpdateItems issued (init + nested)", 2, tbl.calls.size());

        // call[0]: init step
        UpdateItemRequest req0 = tbl.calls.get(0);
        assertTrue("init call must use if_not_exists",
                req0.updateExpression().contains("if_not_exists"));
        assertFalse("init call must NOT use nested #m.#b",
                req0.updateExpression().contains("#m.#b"));
        assertNotNull("init call must carry :empty",
                req0.expressionAttributeValues().get(":empty"));
        assertTrue("init :empty must be an empty map",
                req0.expressionAttributeValues().get(":empty").m().isEmpty());

        // call[1]: nested write
        UpdateItemRequest req1 = tbl.calls.get(1);
        assertTrue("nested call must use #m.#b path",
                req1.updateExpression().contains("#m.#b"));
        AttributeValue bmap = req1.expressionAttributeValues().get(":bmap");
        assertNotNull(":bmap must be present", bmap);
        assertEquals("syncId inside :bmap", "az@abc001", bmap.m().get("syncId").s());
        assertEquals("EAN #b must resolve to meridian-azimuth-v1",
                "meridian-azimuth-v1", req1.expressionAttributeNames().get("#b"));

        // Stored row must carry the entry (stateful check)
        AttributeValue sbm = tbl.storedRow.get("syncIdByManifest");
        assertNotNull("syncIdByManifest must be in stored row after write", sbm);
        assertNotNull("stored map must contain meridian-azimuth-v1",
                sbm.m().get("meridian-azimuth-v1"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 9. MUST 2: two writes for different non-baseline bases, both given the same
    //    stale row (no syncIdByManifest) → stored map holds BOTH bases.
    //
    //    StatefulFakeTable applies if_not_exists and nested SET semantics.
    //    Two-step fix: azimuth gets init+nested, windrose gets init(no-op)+nested.
    //    Both bases written.
    //
    //    Mutant (single-step if_not_exists(#m, :fullmap) → :fullmap = {azimuth: ...}):
    //      – azimuth call: map absent → if_not_exists creates {azimuth: ...}
    //      – windrose call: map present → if_not_exists is a no-op → windrose missing
    //      → assertNotNull(storedMap.get("meridian-windrose-v1")) FAILS.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testAllRow_twoModels_staleRow_bothBasesWritten_MUST2() {
        StatefulFakeTable tbl = new StatefulFakeTable();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(tbl, "table");
        Map<String, AttributeValue> allRow = allRow("cmp-m2-01");
        // No syncIdByManifest in the row (stale processor cache)

        boolean ok1 = sink.writeRowSyncId(allRow, "meridian-azimuth-v1",  "az@abc001", 1_000L);
        boolean ok2 = sink.writeRowSyncId(allRow, "meridian-windrose-v1", "wr@abc001", 2_000L);

        assertTrue("first write must succeed",  ok1);
        assertTrue("second write must succeed", ok2);

        // The stored map must contain BOTH bases after both writes
        AttributeValue sbm = tbl.storedRow.get("syncIdByManifest");
        assertNotNull("syncIdByManifest must be present in stored row", sbm);

        AttributeValue azEntry = sbm.m().get("meridian-azimuth-v1");
        assertNotNull("stored map must contain meridian-azimuth-v1", azEntry);
        assertEquals("azimuth syncId must be az@abc001",
                "az@abc001", azEntry.m().get("syncId").s());

        AttributeValue wrEntry = sbm.m().get("meridian-windrose-v1");
        assertNotNull("stored map must contain meridian-windrose-v1 — " +
                "FAILS with mutant (single-step if_not_exists(#m, :fullmap)) " +
                "because the second if_not_exists is a no-op", wrEntry);
        assertEquals("windrose syncId must be wr@abc001",
                "wr@abc001", wrEntry.m().get("syncId").s());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // S2: first AZIMUTH write on a row that carries the baseline's top-level
    //    syncId must NOT produce a previousSyncIds entry for azimuth.
    //    Two-step: assertions now check call[1] (the nested write).
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testAllRow_firstAzimuthWrite_noSyncIdByManifest_noPreviousSyncIds_S2() {
        DynamoSyncStatusSinkTest.FakeDynamo fake = new DynamoSyncStatusSinkTest.FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");

        // Row has the baseline's top-level syncId but no syncIdByManifest[azimuth]
        Map<String, AttributeValue> allRow = allRow("cmp-s2-01");
        allRow.put("syncId",      AttributeValue.fromS("retired-base-v1@baseline001"));
        allRow.put("syncIdSince", AttributeValue.fromN("1000"));
        // No syncIdByManifest

        // First AZIMUTH write — no previous AZIMUTH entry exists
        sink.writeRowSyncId(allRow, "meridian-azimuth-v1", "az@first001", 2_000L);

        // Two-step: call[0]=init, call[1]=nested write
        assertEquals("two UpdateItems issued (init + nested)", 2, fake.calls.size());
        // S2 assertion applies to the nested write (call[1])
        UpdateItemRequest req = fake.calls.get(1);

        // No previousSyncIds: the azimuth base has no prior entry and must not inherit the
        // baseline's top-level syncId (S2: migration fallback is baseline-only).
        assertFalse("no :pids for first AZIMUTH write (S2: fallback is baseline-only)",
                req.expressionAttributeValues().containsKey(":pids"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // StatefulFakeTable: simulates DynamoDB semantics for the two-step per-model
    // write.  Holds one row's attributes.  Applies:
    //   – if_not_exists(#m, :X): sets #m to :X if absent; no-op if present.
    //   – #m.#b = :bmap: adds/updates the nested entry; throws
    //     ValidationException if #m is absent (real DynamoDB behaviour).
    // Used by test C2 (MUST 1) and test MUST2.
    // ─────────────────────────────────────────────────────────────────────────

    private static class StatefulFakeTable extends DynamoSyncStatusSinkTest.FakeDynamo {
        final Map<String, AttributeValue> storedRow = new LinkedHashMap<>();

        @Override
        public software.amazon.awssdk.services.dynamodb.model.UpdateItemResponse updateItem(
                software.amazon.awssdk.services.dynamodb.model.UpdateItemRequest req) {
            String expr = req.updateExpression() == null ? "" : req.updateExpression();
            Map<String, String> ean = req.expressionAttributeNames() != null
                    ? req.expressionAttributeNames() : Collections.emptyMap();
            Map<String, AttributeValue> eav = req.expressionAttributeValues() != null
                    ? req.expressionAttributeValues() : Collections.emptyMap();

            String mAttr = ean.get("#m");   // "syncIdByManifest" or null
            String bAttr = ean.get("#b");   // manifestBase or null

            if (expr.contains("#m.#b")) {
                // Nested write: throw ValidationException if parent map absent (DynamoDB behaviour)
                if (mAttr == null || !storedRow.containsKey(mAttr)) {
                    throw DynamoDbException.builder()
                            .message("The document path provided in the update expression is "
                                    + "invalid for update")
                            .build();
                }
            }

            // Record call and do the unused-key check (parent FakeDynamo)
            super.updateItem(req);

            // Apply the update to storedRow
            if (expr.contains("#m.#b")) {
                // Nested write: map already verified present above
                Map<String, AttributeValue> current = new LinkedHashMap<>(storedRow.get(mAttr).m());
                if (bAttr != null && eav.containsKey(":bmap")) {
                    current.put(bAttr, eav.get(":bmap"));
                }
                storedRow.put(mAttr, AttributeValue.fromM(current));
            } else if (expr.contains("if_not_exists")) {
                // if_not_exists(#m, :X): initialize if absent; no-op if present
                if (mAttr != null && !storedRow.containsKey(mAttr)) {
                    // Accept :empty (two-step fix) or :fullmap (mutant path)
                    AttributeValue initVal = eav.containsKey(":empty")
                            ? eav.get(":empty") : eav.get(":fullmap");
                    if (initVal != null) {
                        // Store a mutable copy so nested writes can extend it
                        storedRow.put(mAttr, AttributeValue.fromM(new LinkedHashMap<>(initVal.m())));
                    }
                }
                // If present, if_not_exists is a no-op → do nothing
            }

            return software.amazon.awssdk.services.dynamodb.model.UpdateItemResponse.builder().build();
        }
    }
}
