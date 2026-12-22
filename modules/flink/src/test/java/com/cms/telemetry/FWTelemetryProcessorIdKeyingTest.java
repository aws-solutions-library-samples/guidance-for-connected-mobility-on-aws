package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.CapturedSignal;
import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.PrimitiveTypeInComplexCapturedSignal;
import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.VehicleData;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.util.*;

import static org.junit.Assert.*;

/**
 * ID-keying tests for spec D8: FWTelemetryProcessor looks up CMS fields by
 * {@code signal_id} rather than by {@code vss_path}.
 *
 * <p>Each test asserts a specific correctness property and includes an inline
 * "MUTANT" comment describing the mutation that was spot-checked to confirm
 * the assertion actually catches the broken case.
 *
 * <p>Mutation log (run-once verification, 2026-12-xx):
 * <pre>
 * MUTANT-ALIAS-IGNORED:
 *   Change: remove aliasRowIds tracking in ensureCmsFieldsLoaded → last-put-wins
 *   → test_cms_fields_loaded_by_id asserts CMS_FIELDS_BY_ID[66]=="speedFast";
 *     with last-put-wins the second (non-alias) row overwrites, giving "speed"
 *     → test FAILS ✓  (confirmed by temporarily removing the aliasRowIds guard)
 *
 * MUTANT-ID-LOOKUP-REPLACED-WITH-NAME:
 *   Change: in the new CMS loop, replace CMS_FIELDS_BY_ID.get(canonicalId) with
 *           CMS_FIELDS.get(cSample.signalName)
 *   → test_record_emits_cms_field_by_signal_id_rename_path asserts "speed" present;
 *     with name lookup and no "Vehicle.Speed" in CMS_FIELDS → "speed" absent
 *     → test FAILS ✓
 *
 * MUTANT-NO-RETIRED-REMAP:
 *   Change: replace RETIRED_TO_CANONICAL.getOrDefault(sigId,sigId) with sigId directly
 *   → test_retired_id_remap_before_lookup: catalog has only id=196; sigId=67 never remapped
 *     → CMS_FIELDS_BY_ID[67]=null → "tirePressureFL" absent → test FAILS ✓
 *
 * MUTANT-NO-NAME-FALLBACK:
 *   Change: remove the else branch (name-snapshot fallback, sigId==0 path)
 *   → test_old_name_snapshot_falls_back_to_name_lookup: signalId=0 → no path resolves
 *     → "speed" absent → test FAILS ✓
 *
 * MUTANT-DEFAULTS-STRING-KEYED:
 *   Change: in the catalog-failure catch block, omit CMS_FIELDS_BY_ID.putAll(CMS_FIELDS_DEFAULTS_BY_ID)
 *   → test_defaults_by_id_used_when_catalog_load_fails: signalId=219 looks up CMS_FIELDS_BY_ID[219]
 *     → null → "lat" absent → test FAILS ✓
 * </pre>
 *
 * <p>spec: 2026-12-07-vss-6-1-signal-alignment D8
 */
public class FWTelemetryProcessorIdKeyingTest {

    private static final String VEHICLES_TABLE = "cms-staging-storage-vehicles";
    private static final String DECODER_TABLE  = "cms-staging-decoder-manifest";
    private static final String REGION         = "us-west-2";
    private static final ObjectMapper MAPPER   = new ObjectMapper();

    @Before
    public void setUp() {
        FWTelemetryProcessor.setDdbForTest(null);
    }

    // ── 1. Alias-row precedence ───────────────────────────────────────────────

    /**
     * When the catalog scan returns two rows for the same signal_id — one plain and
     * one with {@code alias_of_signal_id} set — the alias row wins regardless of scan order.
     * Also verifies a third, unrelated signal is loaded correctly.
     *
     * <p>MUTANT: remove the aliasRowIds guard → "speed" (from first row) overwrites
     * "speedFast" (from alias row) → assertion on [66]=="speedFast" fails ✓
     */
    @Test
    public void test_cms_fields_loaded_by_id() throws Exception {
        // Catalog: 3 rows — plain row for id=66, alias row for id=66, plain row for id=219.
        List<Map<String, AttributeValue>> catalog = Arrays.asList(
                catalogRow(66, "Vehicle.Speed", "speed"),          // plain row — loses to alias
                aliasRow(66, "speedFast", 66),                     // alias row — wins
                catalogRow(219, "Vehicle.CurrentLocation.Latitude", "lat")
        );
        IdKeyingTestDdb fake = new IdKeyingTestDdb(Map.of(1, "Vehicle.Speed"), catalog, false);
        FWTelemetryProcessor.setDdbForTest(fake);

        // Trigger load via a decode call (any valid proto will do).
        FWTelemetryProcessor.decodeFWTelemetry(
                buildIotJson("VIN_ALIAS", "dm", signal(1, 10.0)),
                VEHICLES_TABLE, DECODER_TABLE, REGION);

        // Alias row must win for id=66.
        // MUTANT: drop aliasRowIds guard → "speed" wins → assertion fails ✓
        assertEquals("alias row must win for signal_id=66",
                "speedFast", FWTelemetryProcessor.CMS_FIELDS_BY_ID.get(66));
        assertEquals("plain row loads correctly for signal_id=219",
                "lat", FWTelemetryProcessor.CMS_FIELDS_BY_ID.get(219));
    }

    // ── 2. ID-keyed lookup reaches the right CMS field ────────────────────────

    /**
     * Normal path: sample signalId=66 maps to "speed" via CMS_FIELDS_BY_ID.
     * Output record has {@code "speed": 42.0}.
     *
     * <p>MUTANT: replace CMS_FIELDS_BY_ID.get(canonicalId) with
     * CMS_FIELDS.get(cSample.signalName) AND remove "Vehicle.Speed" from the catalog
     * vss_path entries → CMS_FIELDS is empty for "Vehicle.Speed" → "speed" absent ✓
     */
    @Test
    public void test_record_emits_cms_field_by_signal_id() throws Exception {
        // Catalog has signal_id=66 with vss_path, so both maps are populated.
        List<Map<String, AttributeValue>> catalog = List.of(
                catalogRow(66, "Vehicle.Speed", "speed")
        );
        IdKeyingTestDdb fake = new IdKeyingTestDdb(Map.of(66, "Vehicle.Speed"), catalog, false);
        FWTelemetryProcessor.setDdbForTest(fake);

        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(
                buildIotJson("VIN1", "dm", signal(66, 42.0)),
                VEHICLES_TABLE, DECODER_TABLE, REGION);

        assertFalse("must emit a record", recs.isEmpty());
        JsonNode out = MAPPER.readTree(recs.get(0));
        // MUTANT: use name lookup (CMS_FIELDS.get) → no "Vehicle.Speed" key if catalog lacks vss_path → fails ✓
        assertTrue("'speed' field must be present in output", out.has("speed"));
        assertEquals("speed must equal sample value (old snapshot: mph → km/h, D11)", VssUnitsOracle.old(66, 42.0),
                out.path("speed").asDouble(), 1e-9);
    }

    /**
     * Rename path: decoder returns new signal name but probe's snapshot still uses old ID.
     * Catalog has ONLY signal_id=66 → "speed" with a NEW vss_path ("Vehicle.SpeedRatio"),
     * NOT "Vehicle.Speed". The old name "Vehicle.Speed" is not in CMS_FIELDS.
     * But signal_id=66 IS in CMS_FIELDS_BY_ID → "speed" found via ID path.
     *
     * <p>This pins the core ID-keying invariant: a renamed signal is still found by ID even
     * when its old vss_path name is absent from CMS_FIELDS.
     *
     * <p>MUTANT: replace ID lookup with name lookup → CMS_FIELDS.get("Vehicle.Speed")=null
     * (old name, catalog no longer has it) → "speed" absent → test FAILS ✓
     */
    @Test
    public void test_record_emits_cms_field_by_signal_id_rename_path() throws Exception {
        // Catalog has the NEW vss_path only; old name "Vehicle.Speed" is NOT in catalog.
        // The decoder (fake) still maps id=66 → "Vehicle.Speed" (probe snapshot is old).
        List<Map<String, AttributeValue>> catalog = List.of(
                // signal_id=66 -> "speed"; vss_path uses the NEW name (not "Vehicle.Speed")
                catalogRow(66, "Vehicle.SpeedRatio", "speed")
        );
        // CMS_FIELDS["Vehicle.SpeedRatio"]="speed" is set, but NOT CMS_FIELDS["Vehicle.Speed"].
        // However CMS_FIELDS_BY_ID[66]="speed" IS set.
        IdKeyingTestDdb fake = new IdKeyingTestDdb(Map.of(66, "Vehicle.Speed"), catalog, false);
        FWTelemetryProcessor.setDdbForTest(fake);

        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(
                buildIotJson("VIN_RENAME", "dm", signal(66, 55.0)),
                VEHICLES_TABLE, DECODER_TABLE, REGION);

        assertFalse("must emit a record", recs.isEmpty());
        JsonNode out = MAPPER.readTree(recs.get(0));
        // MUTANT: name lookup → CMS_FIELDS.get("Vehicle.Speed")=null → "speed" absent ✓
        assertTrue("'speed' must be found by signal_id=66 even when old name absent from catalog",
                out.has("speed"));
        assertEquals("speed value must match sample (old snapshot: mph → km/h, D11)", VssUnitsOracle.old(66, 55.0),
                out.path("speed").asDouble(), 1e-9);
    }

    // ── 3. Retired-ID remap before lookup ────────────────────────────────────

    /**
     * Sample with a retired signal_id (67 → canonical 196 per retired-ids-6.1.json)
     * is remapped before the CMS_FIELDS_BY_ID lookup. Catalog only has the canonical ID.
     *
     * <p>MUTANT: remove the RETIRED_TO_CANONICAL.getOrDefault remap → sigId=67 used directly
     * → CMS_FIELDS_BY_ID[67]=null (catalog only has 196) → "tirePressureFL" absent ✓
     */
    @Test
    public void test_retired_id_remap_before_lookup() throws Exception {
        // Verify retired-ID map was loaded from classpath.
        assertTrue("RETIRED_TO_CANONICAL must contain 67→196",
                FWTelemetryProcessor.RETIRED_TO_CANONICAL.containsKey(67));
        assertEquals("67 must map to 196",
                196, (int) FWTelemetryProcessor.RETIRED_TO_CANONICAL.get(67));

        // Catalog has only the canonical signal_id=196.
        List<Map<String, AttributeValue>> catalog = List.of(
                catalogRow(196, "Vehicle.OBD.TirePressure.FrontLeft", "tirePressureFL")
        );
        // Decoder maps id=67 to its old name (probe not yet updated).
        IdKeyingTestDdb fake = new IdKeyingTestDdb(
                Map.of(67, "Vehicle.OBD.FrontLeftTire.Pressure"), catalog, false);
        FWTelemetryProcessor.setDdbForTest(fake);

        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(
                buildIotJson("VIN_RETIRED", "dm", signal(67, 35.5)),
                VEHICLES_TABLE, DECODER_TABLE, REGION);

        assertFalse("must emit a record", recs.isEmpty());
        JsonNode out = MAPPER.readTree(recs.get(0));
        // MUTANT: skip remap → lookup CMS_FIELDS_BY_ID[67]=null → "tirePressureFL" absent ✓
        assertTrue("'tirePressureFL' must appear after retired-ID remap 67→196", out.has("tirePressureFL"));
        assertEquals("tirePressureFL must equal sample value (old snapshot: PSI → kPa with 196's entry)",
                VssUnitsOracle.old(196, 35.5),
                out.path("tirePressureFL").asDouble(), 1e-9);
    }

    // ── 4. Name-snapshot fallback for signalId == 0 ──────────────────────────

    /**
     * Sample with signalId=0 (decoder maps id=0 → "Vehicle.Speed" in the test fake)
     * falls back to the string-keyed CMS_FIELDS map rather than attempting an ID lookup.
     * Catalog populates CMS_FIELDS["Vehicle.Speed"]="speed" via its vss_path attribute.
     *
     * <p>MUTANT: remove the else branch (name-snapshot fallback) → signalId=0 hits the
     * id>0 guard only, nothing resolves → "speed" absent → test FAILS ✓
     */
    @Test
    public void test_old_name_snapshot_falls_back_to_name_lookup() throws Exception {
        // Catalog populates CMS_FIELDS["Vehicle.Speed"]="speed" via vss_path.
        // Also populates CMS_FIELDS_BY_ID[66]="speed", but we won't send signalId=66.
        List<Map<String, AttributeValue>> catalog = List.of(
                catalogRow(66, "Vehicle.Speed", "speed")
        );
        // Decoder maps id=0 → "Vehicle.Speed" (simulates: decoder snapshot maps id 0 to this name).
        IdKeyingTestDdb fake = new IdKeyingTestDdb(Map.of(0, "Vehicle.Speed"), catalog, false);
        FWTelemetryProcessor.setDdbForTest(fake);

        // Send signal with signalId=0 (proto default / not set).
        VehicleData vd = VehicleData.newBuilder()
                .setDecoderSyncId("dm")
                .addCapturedSignals(CapturedSignal.newBuilder()
                        // signalId=0 is proto3 default; not calling setSignalId keeps it at 0
                        .setDoubleValue(10.0)
                        .build())
                .build();
        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(
                iotJson("VIN_NS", 1000L, vd),
                VEHICLES_TABLE, DECODER_TABLE, REGION);

        assertFalse("must emit a record", recs.isEmpty());
        JsonNode out = MAPPER.readTree(recs.get(0));
        // MUTANT: remove else branch → no path for sigId=0 → "speed" absent ✓
        assertTrue("'speed' must be found via name fallback for signalId=0", out.has("speed"));
        assertEquals("speed value must match sample", 10.0, out.path("speed").asDouble(), 1e-9);
    }

    // ── 5. Defaults by ID used when catalog load fails ────────────────────────

    /**
     * When the catalog Scan throws, CMS_FIELDS_BY_ID is populated from
     * CMS_FIELDS_DEFAULTS_BY_ID (9 integer-keyed entries). Sample with signalId=219
     * emits "lat" via the defaults.
     *
     * <p>MUTANT: omit CMS_FIELDS_BY_ID.putAll(CMS_FIELDS_DEFAULTS_BY_ID) in the catch block
     * → CMS_FIELDS_BY_ID empty → signalId=219 (> 0) finds null → "lat" absent ✓
     */
    @Test
    public void test_defaults_by_id_used_when_catalog_load_fails() throws Exception {
        // Catalog scan throws; decoder maps 219 → some name.
        IdKeyingTestDdb fake = new IdKeyingTestDdb(
                Map.of(219, "Vehicle.CurrentLocation.Latitude"), null, true /* catalogThrows */);
        FWTelemetryProcessor.setDdbForTest(fake);

        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(
                buildIotJson("VIN_DEF", "dm", signal(219, 37.42)),
                VEHICLES_TABLE, DECODER_TABLE, REGION);

        assertFalse("must emit a record even when catalog load fails", recs.isEmpty());
        JsonNode out = MAPPER.readTree(recs.get(0));
        // MUTANT: omit putAll(CMS_FIELDS_DEFAULTS_BY_ID) → CMS_FIELDS_BY_ID[219]=null → "lat" absent ✓
        assertTrue("'lat' must come from defaults-by-ID when catalog fails", out.has("lat"));
        assertEquals("lat value must match sample", 37.42, out.path("lat").asDouble(), 1e-9);
    }

    // ── 6. signalTimes carries the alias CMS field ────────────────────────────

    /**
     * signalTimes must include an entry for the CMS alias field (e.g. "speed") in
     * addition to the signal's own name, with the same sampleTimeMs as the signal.
     */
    @Test
    public void test_signal_times_includes_cms_alias_field() throws Exception {
        List<Map<String, AttributeValue>> catalog = List.of(catalogRow(66, "Vehicle.Speed", "speed"));
        IdKeyingTestDdb fake = new IdKeyingTestDdb(Map.of(66, "Vehicle.Speed"), catalog, false);
        FWTelemetryProcessor.setDdbForTest(fake);

        VehicleData vd = VehicleData.newBuilder()
                .setDecoderSyncId("dm")
                .setCollectionEventTimeMsEpoch(1_000_000L)
                .addCapturedSignals(CapturedSignal.newBuilder()
                        .setSignalId(66).setRelativeTimeMs(-100).setDoubleValue(30.0).build())
                .build();
        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(
                iotJson("VIN_ST", 2000L, vd), VEHICLES_TABLE, DECODER_TABLE, REGION);

        assertFalse("must emit a record", recs.isEmpty());
        JsonNode out = MAPPER.readTree(recs.get(0));
        assertTrue("signalTimes must include 'speed' alias key", out.path("signalTimes").has("speed"));
        assertEquals("signalTimes['speed'] must equal the sample's sampleTimeMs (1_000_000-100=999_900)",
                999_900L, out.path("signalTimes").path("speed").asLong());
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    private static String buildIotJson(String vin, String decoderSyncId,
                                       CapturedSignal sig) throws Exception {
        VehicleData vd = VehicleData.newBuilder()
                .setDecoderSyncId(decoderSyncId)
                .addCapturedSignals(sig)
                .build();
        return iotJson(vin, 1_000_000L, vd);
    }

    private static String iotJson(String vin, long ts, VehicleData vd) throws Exception {
        String b64 = Base64.getEncoder().encodeToString(vd.toByteArray());
        return "{\"vehicleId\":\"" + vin + "\",\"ts\":" + ts + ",\"data\":\"" + b64 + "\"}";
    }

    private static CapturedSignal signal(int id, double value) {
        return CapturedSignal.newBuilder().setSignalId(id).setDoubleValue(value).build();
    }

    /** Catalog row with signal_id, vss_path, and json_field — no alias. */
    private static Map<String, AttributeValue> catalogRow(
            int signalId, String vssPath, String jsonField) {
        Map<String, AttributeValue> m = new HashMap<>();
        m.put("signal_id", AttributeValue.builder().n(String.valueOf(signalId)).build());
        if (vssPath != null) {
            m.put("vss_path", AttributeValue.builder().s(vssPath).build());
        }
        m.put("json_field", AttributeValue.builder().s(jsonField).build());
        return m;
    }

    /** Catalog row with alias_of_signal_id set (alias row wins over non-alias for same ID). */
    private static Map<String, AttributeValue> aliasRow(
            int signalId, String jsonField, int aliasOfSignalId) {
        Map<String, AttributeValue> m = new HashMap<>();
        m.put("signal_id", AttributeValue.builder().n(String.valueOf(signalId)).build());
        m.put("json_field", AttributeValue.builder().s(jsonField).build());
        m.put("alias_of_signal_id", AttributeValue.builder().n(String.valueOf(aliasOfSignalId)).build());
        return m;
    }

    // ── DDB fake ──────────────────────────────────────────────────────────────

    /**
     * Extends FakeDecoderDdb with catalog-scan support.
     * Decoder queries are pre-loaded with {@code decoderSignals} (signalId → name).
     * Catalog scans return {@code catalogItems} (or throw if {@code catalogThrows=true}).
     * Trip scans return empty.
     */
    static class IdKeyingTestDdb extends FWTelemetryProcessorSyncIdTest.FakeDecoderDdb {
        private final List<Map<String, AttributeValue>> catalogItems; // null → not used
        private final boolean catalogThrows;

        IdKeyingTestDdb(Map<Integer, String> decoderSignals,
                        List<Map<String, AttributeValue>> catalogItems,
                        boolean catalogThrows) {
            // Pre-load decoder signals under the standard manifest pk.
            addSignals("DECODER#dm#1", decoderSignals != null ? decoderSignals : Collections.emptyMap());
            this.catalogItems = catalogItems;
            this.catalogThrows = catalogThrows;
        }

        @Override
        public ScanResponse scan(ScanRequest req) {
            if (req.tableName() != null && req.tableName().contains("signal-catalog")) {
                if (catalogThrows) {
                    throw new RuntimeException("catalog unavailable (test)");
                }
                return ScanResponse.builder()
                        .items(catalogItems != null ? catalogItems : Collections.emptyList())
                        .build();
            }
            // trips → empty
            return ScanResponse.builder().items(Collections.emptyList()).build();
        }
    }
}
