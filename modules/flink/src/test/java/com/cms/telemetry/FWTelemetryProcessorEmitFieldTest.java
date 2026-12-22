package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.CapturedSignal;
import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.VehicleData;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.ScanRequest;
import software.amazon.awssdk.services.dynamodb.model.ScanResponse;

import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.*;

import static org.junit.Assert.*;

/**
 * One emitted CMS field per signal ID (spec 2026-12-07-vss-6-1-signal-alignment D10, task D2.2).
 *
 * <p>After D10's merges the catalog holds, per canonical ID, the primary row plus alias rows (the
 * retired rows, {@code signal_id} = {@code alias_of_signal_id} = the canonical ID). The primary row
 * carries {@code emit_json_field}; {@code FWTelemetryProcessor} emits that field for the ID
 * whatever the scan order, and keeps today's alias-row rule for IDs without one.
 *
 * <p>The catalog fake applies the scan's {@code projectionExpression}, so an attribute the scan
 * does not project is not seen (as with DynamoDB).
 *
 * <p>Mutation log (D2.2):
 * <pre>
 * (P1) processor ignores emit_json_field (alias rows win again)  → merged-group tests fail
 *      (CMS_FIELDS_BY_ID[175] = an alias row's field)
 * (P2) emit_json_field dropped from the scan projection           → merged-group tests fail
 * (D1) CMS_FIELDS_DEFAULTS_BY_ID keyed by 61 instead of 243       → retired-61 degraded test fails
 * (N1) name map ignores emit_json_field (last row's path wins)     → merged-group alias-first test fails
 * </pre>
 */
public class FWTelemetryProcessorEmitFieldTest {

    private static final String VEHICLES_TABLE = "cms-staging-storage-vehicles";
    private static final String DECODER_TABLE  = "cms-staging-decoder-manifest";
    private static final String REGION         = "us-west-2";
    private static final ObjectMapper MAPPER   = new ObjectMapper();
    private static final Path CLEANUP =
            Paths.get("..", "..", "deployment", "config", "vss", "cleanup-6.1.json");

    // Merged group: canonical 175 (primary, emit "cabin_temp"); retired 23 and 174 are alias rows.
    private static final int CANONICAL = 175;
    private static final int RETIRED   = 23;   // retired-ids-6.1.json: 23 → 175
    private static final Set<String> GROUP_FIELDS =
            Set.of("cabin_temp", "hvacCabinTemp", "cabin_temp_actual");

    // One of the 7 camelCase pairs: 265 primary "remote_start_active", alias "remoteStartActive".
    private static final int PAIR = 265;
    private static final Set<String> PAIR_FIELDS = Set.of("remote_start_active", "remoteStartActive");

    private static final Map<Integer, String> DECODER = Map.of(
            CANONICAL, "Vehicle.Cabin.HVAC.AmbientAirTemperature",
            RETIRED,   "Vehicle.Cabin.HVAC.CabinTemperature.Old",
            PAIR,      "Vehicle.CMS.Powertrain.RemoteStart.IsActive",
            // Retired IDs under neutral names: the degraded-mode remap is keyed by ID, not by path.
            61,        "Vehicle.Test.Retired61",
            50,        "Vehicle.Test.Retired50");

    @Before
    public void setUp() {
        FWTelemetryProcessor.setDdbForTest(null);
    }

    private static List<Map<String, AttributeValue>> catalogAliasFirst() {
        return List.of(
                aliasRow(CANONICAL, "Vehicle.Cabin.HVAC.AmbientAirTemperature", "hvacCabinTemp"),
                aliasRow(CANONICAL, "Vehicle.Cabin.HVAC.AmbientAirTemperature", "cabin_temp_actual"),
                primaryRow(CANONICAL, "Vehicle.Cabin.HVAC.AmbientAirTemperature", "cabin_temp", "cabin_temp"),
                aliasRow(PAIR, "Vehicle.CMS.Powertrain.RemoteStart.IsActive", "remoteStartActive"),
                primaryRow(PAIR, "Vehicle.CMS.Powertrain.RemoteStart.IsActive", "remote_start_active",
                        "remoteStartActive"));
    }

    private static List<Map<String, AttributeValue>> catalogPrimaryFirst() {
        List<Map<String, AttributeValue>> l = new ArrayList<>(catalogAliasFirst());
        Collections.reverse(l);
        return l;
    }

    // ── Merged group: canonical and retired samples each yield the emit field only ──

    @Test
    public void merged_group_emits_emit_field_alias_rows_first() throws Exception {
        assertMergedGroup(catalogAliasFirst());
    }

    @Test
    public void merged_group_emits_emit_field_primary_first() throws Exception {
        assertMergedGroup(catalogPrimaryFirst());
    }

    private void assertMergedGroup(List<Map<String, AttributeValue>> catalog) throws Exception {
        assertEquals("fixture: 23 must retire to 175", CANONICAL,
                (int) FWTelemetryProcessor.RETIRED_TO_CANONICAL.get(RETIRED));

        JsonNode canon = decode(catalog, CANONICAL, 21.5);
        assertEquals("canonical-ID sample: exactly the emit field", Set.of("cabin_temp"),
                present(canon, GROUP_FIELDS));
        // "dm" is an old snapshot: 175 converts °F → Celsius (D11).
        assertEquals(VssUnitsOracle.old(CANONICAL, 21.5), canon.path("cabin_temp").asDouble(), 1e-9);

        // Name-keyed map (name-only samples, signalId 0): the shared path maps to the emit field too.
        assertEquals("CMS_FIELDS[canonical path] is the emit field", "cabin_temp",
                FWTelemetryProcessor.CMS_FIELDS.get("Vehicle.Cabin.HVAC.AmbientAirTemperature"));

        JsonNode retired = decode(catalog, RETIRED, 22.5);
        assertEquals("retired-ID sample: exactly the emit field", Set.of("cabin_temp"),
                present(retired, GROUP_FIELDS));
        assertEquals("retired 23 converts with 175's entry", VssUnitsOracle.old(CANONICAL, 22.5),
                retired.path("cabin_temp").asDouble(), 1e-9);
    }

    // ── The 7-pair output is unchanged (alias's camelCase field) ──────────────

    @Test
    public void camel_case_pair_unchanged_alias_rows_first() throws Exception {
        assertPair(catalogAliasFirst());
    }

    @Test
    public void camel_case_pair_unchanged_primary_first() throws Exception {
        assertPair(catalogPrimaryFirst());
    }

    private void assertPair(List<Map<String, AttributeValue>> catalog) throws Exception {
        JsonNode out = decode(catalog, PAIR, 1.0);
        assertEquals("pair: exactly the camelCase alias field", Set.of("remoteStartActive"),
                present(out, PAIR_FIELDS));
    }

    /** Without emit_json_field the alias row still wins in both orders (today's rule). */
    @Test
    public void pair_without_emit_field_keeps_alias_rule() throws Exception {
        List<Map<String, AttributeValue>> primaryFirst = List.of(
                primaryRow(PAIR, "Vehicle.CMS.Powertrain.RemoteStart.IsActive", "remote_start_active", null),
                aliasRow(PAIR, "Vehicle.CMS.Powertrain.RemoteStart.IsActive", "remoteStartActive"));
        List<Map<String, AttributeValue>> aliasFirst = new ArrayList<>(primaryFirst);
        Collections.reverse(aliasFirst);
        for (List<Map<String, AttributeValue>> cat : List.of(primaryFirst, aliasFirst)) {
            assertEquals(Set.of("remoteStartActive"), present(decode(cat, PAIR, 1.0), PAIR_FIELDS));
        }
    }

    // ── Degraded mode: catalog unavailable ────────────────────────────────────

    /** Retired 61 → canonical 243; the defaults hold 243, so the remap still finds "odometer". */
    @Test
    public void retired_61_yields_odometer_when_catalog_unavailable() throws Exception {
        JsonNode out = decodeCatalogDown(61, 12345.0);
        assertTrue("retired 61 must emit 'odometer' via canonical 243 in degraded mode", out.has("odometer"));
        assertEquals("61 converts with 243's entry (miles → m)", VssUnitsOracle.old(243, 12345.0),
                out.path("odometer").asDouble(), 1e-9);
    }

    /** Retired 50 → canonical 257 (coolant), which stays apart from 57's "engineTemp". */
    @Test
    public void retired_50_yields_coolant_temp_when_catalog_unavailable() throws Exception {
        JsonNode out = decodeCatalogDown(50, 90.0);
        assertTrue("retired 50 must emit 'coolant_temp' via canonical 257", out.has("coolant_temp"));
        assertFalse("coolant must not be emitted as 57's engineTemp", out.has("engineTemp"));
    }

    /** No default key is a retired ID; a merged ID's default value is its emit_json_field. */
    @Test
    public void defaults_by_id_hold_canonicals_with_emit_fields() throws Exception {
        Map<Integer, String> defaults = FWTelemetryProcessor.CMS_FIELDS_DEFAULTS_BY_ID;
        JsonNode emit = MAPPER.readTree(Files.readAllBytes(CLEANUP)).path("emit_json_field");
        assertTrue("cleanup-6.1.json must carry emit_json_field", emit.size() > 0);
        for (Map.Entry<Integer, String> e : defaults.entrySet()) {
            assertFalse("default key " + e.getKey() + " is a retired ID",
                    FWTelemetryProcessor.RETIRED_TO_CANONICAL.containsKey(e.getKey()));
            JsonNode want = emit.get(String.valueOf(e.getKey()));
            if (want != null) {
                assertEquals("default for merged ID " + e.getKey(), want.asText(), e.getValue());
            }
        }
        assertEquals("odometer", defaults.get(243));
        assertEquals("coolant_temp", defaults.get(257));
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    private static Set<String> present(JsonNode out, Set<String> fields) {
        Set<String> s = new TreeSet<>();
        for (String f : fields) if (out.has(f)) s.add(f);
        return s;
    }

    private static JsonNode decode(List<Map<String, AttributeValue>> catalog, int signalId, double v)
            throws Exception {
        FWTelemetryProcessor.setDdbForTest(new ProjectingCatalogDdb(DECODER, catalog, false));
        return decodeOne(signalId, v);
    }

    private static JsonNode decodeCatalogDown(int signalId, double v) throws Exception {
        FWTelemetryProcessor.setDdbForTest(new ProjectingCatalogDdb(DECODER, null, true));
        return decodeOne(signalId, v);
    }

    private static JsonNode decodeOne(int signalId, double v) throws Exception {
        VehicleData vd = VehicleData.newBuilder()
                .setDecoderSyncId("dm")
                .addCapturedSignals(CapturedSignal.newBuilder().setSignalId(signalId).setDoubleValue(v).build())
                .build();
        String b64 = Base64.getEncoder().encodeToString(vd.toByteArray());
        String iot = "{\"vehicleId\":\"VIN_EMIT\",\"ts\":1000000,\"data\":\"" + b64 + "\"}";
        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(iot, VEHICLES_TABLE, DECODER_TABLE, REGION);
        assertFalse("must emit a record", recs.isEmpty());
        return MAPPER.readTree(recs.get(0));
    }

    private static Map<String, AttributeValue> primaryRow(int id, String path, String field, String emit) {
        Map<String, AttributeValue> m = new HashMap<>();
        m.put("signal_id", AttributeValue.builder().n(String.valueOf(id)).build());
        m.put("vss_path", AttributeValue.builder().s(path).build());
        m.put("json_field", AttributeValue.builder().s(field).build());
        m.put("status", AttributeValue.builder().s("active").build());
        if (emit != null) m.put("emit_json_field", AttributeValue.builder().s(emit).build());
        return m;
    }

    private static Map<String, AttributeValue> aliasRow(int canonical, String path, String field) {
        Map<String, AttributeValue> m = primaryRow(canonical, path, field, null);
        m.put("alias_of_signal_id", AttributeValue.builder().n(String.valueOf(canonical)).build());
        return m;
    }

    /** Catalog fake that returns only the attributes named in the scan's projection. */
    static class ProjectingCatalogDdb extends FWTelemetryProcessorIdKeyingTest.IdKeyingTestDdb {
        private final List<Map<String, AttributeValue>> items;
        private final boolean down;

        ProjectingCatalogDdb(Map<Integer, String> decoder, List<Map<String, AttributeValue>> items, boolean down) {
            super(decoder, items, down);
            this.items = items;
            this.down = down;
        }

        @Override
        public ScanResponse scan(ScanRequest req) {
            if (req.tableName() == null || !req.tableName().contains("signal-catalog") || down) {
                return super.scan(req);
            }
            Set<String> keep = new HashSet<>();
            for (String a : req.projectionExpression().split(",")) keep.add(a.trim());
            List<Map<String, AttributeValue>> out = new ArrayList<>();
            for (Map<String, AttributeValue> it : items) {
                Map<String, AttributeValue> p = new HashMap<>(it);
                p.keySet().retainAll(keep);
                out.add(p);
            }
            return ScanResponse.builder().items(out).build();
        }
    }
}
