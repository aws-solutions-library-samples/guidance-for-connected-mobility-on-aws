package com.cms.fwelakewriter;

import com.cms.fwedecode.DdbSignalNameResolver;
import com.cms.fwedecode.DecodedUpload;
import com.cms.fwedecode.FweUploadDecoder;
import com.cms.fwedecode.Sample;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.apache.flink.table.data.GenericRowData;
import org.junit.jupiter.api.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.QueryRequest;
import software.amazon.awssdk.services.dynamodb.model.QueryResponse;

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.*;

import static org.junit.jupiter.api.Assertions.*;

/**
 * D11 "In readers" (spec 2026-12-07-vss-6-1-signal-alignment, T3.10 U2a): the lake writer converts a sample decoded
 * with a snapshot that predates the switch before it writes {@code value_double}, so an old-snapshot upload in the
 * old unit and a new-snapshot upload in the VSS unit store the same value. A retired ID is re-IDed to its canonical
 * and converted with the canonical's entry (D10). Runs the production path: {@link DdbSignalNameResolver} over a
 * fake decoder table → {@link FweSampleLakeWriter#withVssUnits} → {@link SampleRows}.
 *
 * <p>Mutation log:
 * <pre>
 * (L1) reader conversion off: withVssUnits keeps u.samples → old_kw_and_new_w_store_the_same_value,
 *      old_fahrenheit_and_new_celsius_store_the_same_value, retired_ids_convert_with_the_canonical_entry,
 *      bare_base_is_old, unknown_units_drop_converted_ids_keep_the_rest FAIL ✓
 * (L2) new-snapshot samples converted too (VssUnitConversions drops the vssUnits early return)
 *      → old_kw_and_new_w_store_the_same_value, old_fahrenheit_and_new_celsius_store_the_same_value,
 *        retired_ids_convert_with_the_canonical_entry FAIL ✓
 * (L3) conversion before remap (wire ID's entry) → retired_ids_convert_with_the_canonical_entry FAIL ✓
 * (L4) resolver treats a missing marker as new (DdbSignalNameResolver starts with vssUnits = true)
 *      → old_kw_and_new_w_store_the_same_value, old_fahrenheit_and_new_celsius_store_the_same_value,
 *        retired_ids_convert_with_the_canonical_entry FAIL ✓
 * (L5) UNKNOWN treated as OLD (VssUnitConversions drop = false) → unknown_units_drop_converted_ids_keep_the_rest,
 *      failed_load_is_unknown_and_not_cached FAIL ✓
 * (L6) UNKNOWN treated as NEW (early return for UNKNOWN too) → unknown_units_drop_converted_ids_keep_the_rest,
 *      failed_load_is_unknown_and_not_cached FAIL ✓
 * (L7) fallback answered OLD (resolver R1/R2 gate returns OLD) → unknown_units_drop_converted_ids_keep_the_rest,
 *      failed_load_is_unknown_and_not_cached FAIL ✓
 * </pre>
 */
class VssUnitsLakeTest {

    private static final long RECV_MS = 1_796_200_000_000L;
    private static final String POWER   = "Vehicle.Powertrain.TractionBattery.CurrentPower";
    private static final String COOLANT = "Vehicle.Powertrain.CombustionEngine.ECT";
    private static final String TPMS    = "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure";

    private final SampleRows rows = new SampleRows(
            new SampleRouter(List.of("Vehicle.CurrentLocation."), Set.of(219, 220)),
            new Plausibility(730L * 24 * 3600, 3_600L), true);

    private final FakeDecoderTable table = new FakeDecoderTable();
    /** The production wiring with retired.ids.remap on: the retired-ID wrapper must pass the units through. */
    private final FweUploadDecoder decoder = new FweUploadDecoder(
            new RetiredIdNameResolver(new DdbSignalNameResolver(table, "decoder")), vin -> vin);

    /**
     * One partition per sync ID; "m@new" and "m" carry vssUnits "6.1", "m@old" has a MANIFEST without it. While
     * {@link #failing} is set every read throws.
     */
    private static final class FakeDecoderTable implements DynamoDbClient {
        volatile boolean failing;

        @Override
        public QueryResponse query(QueryRequest req) {
            if (failing) throw new RuntimeException("simulated throttle");
            String pk = req.expressionAttributeValues().get(":pk").s();
            List<Map<String, AttributeValue>> items = new ArrayList<>();
            if (!Set.of("DECODER#m@old#1", "DECODER#m@new#1", "DECODER#m#1").contains(pk)) {
                return QueryResponse.builder().items(items).build();
            }
            for (Map.Entry<Integer, String> e : Map.of(267, POWER, 257, COOLANT, 196, TPMS).entrySet()) {
                items.add(Map.of("signalId", AttributeValue.fromN(String.valueOf(e.getKey())),
                        "fullyQualifiedName", AttributeValue.fromS(e.getValue())));
            }
            Map<String, AttributeValue> manifest = new HashMap<>();
            manifest.put("sk", AttributeValue.fromS("MANIFEST"));
            if (!pk.equals("DECODER#m@old#1")) manifest.put("vssUnits", AttributeValue.fromS("6.1"));
            items.add(manifest);
            return QueryResponse.builder().items(items).build();
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    private double stored(String syncId, int id, String name, double value) {
        List<GenericRowData> r = storedRows(decoder, syncId, new Sample("v1", name, id, RECV_MS - 1_000, value, syncId,
                null, false));
        assertEquals(1, r.size());
        return (Double) r.get(0).getField(4);
    }

    private List<GenericRowData> storedRows(FweUploadDecoder d, String syncId, Sample... samples) {
        DecodedUpload u = new DecodedUpload("v1", "VIN1", RECV_MS, RECV_MS - 1_000, 7L,
                syncId, null, "sha", null, List.of(samples));
        return rows.convert(FweSampleLakeWriter.withVssUnits(u, d), n -> {}).signalRows;
    }

    private static Sample num(String syncId, int id, String name, double v) {
        return new Sample("v1", name, id, RECV_MS - 1_000, v, syncId, null, false);
    }

    /** signal_id (field 2) → value_double (field 4) of the stored rows. */
    private static Map<Integer, Double> byId(List<GenericRowData> rs) {
        Map<Integer, Double> m = new LinkedHashMap<>();
        for (GenericRowData r : rs) m.put((Integer) r.getField(2), (Double) r.getField(4));
        return m;
    }

    private static double oracle(int canonicalId, double raw) throws Exception {
        JsonNode e = new ObjectMapper()
                .readTree(Files.readString(Path.of("../../deployment/config/vss/conversions-6.1.json")))
                .get(String.valueOf(canonicalId));
        return e.get("factor").asDouble() * raw + e.get("offset").asDouble();
    }

    @Test
    void old_kw_and_new_w_store_the_same_value() {
        assertEquals(50_000.0, stored("m@old", 267, POWER, 50.0), 1e-9);
        assertEquals(50_000.0, stored("m@new", 267, POWER, 50_000.0), 1e-9);
    }

    @Test
    void old_fahrenheit_and_new_celsius_store_the_same_value() {
        assertEquals(100.0, stored("m@old", 257, COOLANT, 212.0), 1e-9);
        assertEquals(100.0, stored("m@new", 257, COOLANT, 100.0), 1e-9);
    }

    @Test
    void retired_ids_convert_with_the_canonical_entry() throws Exception {
        assertEquals(257, RetiredIds.canonical(50));
        assertEquals(196, RetiredIds.canonical(67));
        assertEquals(100.0, stored("m@old", 50, COOLANT, 212.0), 1e-9);
        assertEquals(oracle(196, 30.0), stored("m@old", 67, TPMS, 30.0), 1e-9);
        assertEquals(oracle(196, 30.0), stored("m@new", 196, TPMS, oracle(196, 30.0)), 1e-9);
    }

    @Test
    void bare_base_is_old() {
        assertEquals(50_000.0, stored("m", 267, POWER, 50.0), 1e-9);
    }

    @Test
    void unknown_units_drop_converted_ids_keep_the_rest() {
        // R1 empty load ("gone@x": no partition) and R2 fallback ("m@gone": base "m" serves the names).
        for (String syncId : List.of("gone@x", "m@gone")) {
            Map<Integer, Double> got = byId(storedRows(decoder, syncId,
                    num(syncId, 267, POWER, 50.0), num(syncId, 56, "Vehicle.Speed", 88.0),
                    num(syncId, 50, COOLANT, 212.0)));
            assertEquals(Map.of(56, 88.0), got, syncId + ": 267 and retired 50 (→ 257) dropped, 56 kept as sent");
        }
    }

    @Test
    void failed_load_is_unknown_and_not_cached() throws Exception {
        FakeDecoderTable t = new FakeDecoderTable();
        DdbSignalNameResolver r = new DdbSignalNameResolver(t, "decoder");
        java.util.concurrent.atomic.AtomicLong now = new java.util.concurrent.atomic.AtomicLong(1_000_000L);
        // The resolver's clock is package-private to fwe-decode; set it reflectively to step past the cooldown.
        java.lang.reflect.Field clock = DdbSignalNameResolver.class.getDeclaredField("clock");
        clock.setAccessible(true);
        clock.set(r, (java.util.function.LongSupplier) now::get);
        FweUploadDecoder d = new FweUploadDecoder(new RetiredIdNameResolver(r), vin -> vin);
        t.failing = true;
        assertEquals(Map.of(56, 88.0), byId(storedRows(d, "m@old",
                num("m@old", 267, POWER, 50.0), num("m@old", 56, "Vehicle.Speed", 88.0))));
        t.failing = false;
        now.addAndGet(60_001L);
        assertEquals(50_000.0, byId(storedRows(d, "m@old", num("m@old", 267, POWER, 50.0))).get(267), 1e-9,
                "the next load after the cooldown reads the MANIFEST and converts");
    }

    @Test
    void failed_decode_passes_through() {
        DecodedUpload u = new DecodedUpload("v1", "VIN1", RECV_MS, 0L, 0L, "", null, null, "bad", List.of());
        DecodedUpload out = FweSampleLakeWriter.withVssUnits(u, decoder);
        assertEquals("bad", out.failureReason);
        assertTrue(out.samples.isEmpty());
    }
}
