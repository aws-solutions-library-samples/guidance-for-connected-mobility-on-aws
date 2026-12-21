package com.cms.fwelakewriter;

import com.cms.fwedecode.DecodedUpload;
import com.cms.fwedecode.FweUploadDecoder;
import com.cms.fwedecode.Sample;
import com.cms.fwedecode.SignalNameResolver;
import org.apache.flink.table.data.GenericRowData;
import org.apache.flink.table.data.StringData;
import org.junit.jupiter.api.Test;

import java.util.*;

import static org.junit.jupiter.api.Assertions.*;

/**
 * U3 (spec 2026-12-07-vss-6-1-signal-alignment D2, D11, T3.10): the lake writer maps the {@code VALUE_MAP} IDs' CMS
 * integers on every upload before it writes the row: 140/271's strings go to {@code value_string} (field 5) with
 * {@code value_double} null, the percent maps to {@code value_double} (field 4); a value with no map entry isn't
 * stored. Runs {@link FweSampleLakeWriter#withVssUnits} → {@link SampleRows}.
 *
 * <p>Mutation log:
 * <pre>
 * (LM1) unmapped raw value passed through (VssValueMaps keeps s) → unmapped_value_is_not_stored FAIL ✓
 * (LM2) map off in withVssUnits (toVssValues not called) → maps_for_every_snapshot_units FAIL ✓
 * </pre>
 */
class VssValueMapsLakeTest {

    private static final long RECV_MS = 1_796_200_000_000L;

    private final SampleRows rows = new SampleRows(
            new SampleRouter(List.of("Vehicle.CurrentLocation."), Set.of(219, 220)),
            new Plausibility(730L * 24 * 3600, 3_600L), true);

    /** Names by ID, and the units answer this test sets. */
    private static FweUploadDecoder decoder(SignalNameResolver.VssUnits units) {
        SignalNameResolver r = new SignalNameResolver() {
            @Override public Map<Integer, String> resolve(String syncId) {
                return Map.of(140, "signal_140", 181, "signal_181", 194, "signal_194", 271, "signal_271",
                        56, "signal_56");
            }
            @Override public SignalNameResolver.VssUnits vssUnits(String syncId) { return units; }
        };
        return new FweUploadDecoder(r, vin -> vin);
    }

    private List<GenericRowData> stored(SignalNameResolver.VssUnits units, Sample... samples) {
        DecodedUpload u = new DecodedUpload("v1", "VIN1", RECV_MS, RECV_MS - 1_000, 7L,
                "m@h", null, "sha", null, List.of(samples));
        return rows.convert(FweSampleLakeWriter.withVssUnits(u, decoder(units)), n -> {}).signalRows;
    }

    private static Sample num(int id, double v) {
        return new Sample("v1", "signal_" + id, id, RECV_MS - 1_000, v, "m@h", null, false);
    }

    private static Map<Integer, Object> byId(List<GenericRowData> rs) {
        Map<Integer, Object> m = new LinkedHashMap<>();
        for (GenericRowData r : rs) {
            Object s = r.getField(5);
            m.put((Integer) r.getField(2), s != null ? s.toString() : r.getField(4));
            if (s != null) assertNull(r.getField(4), "a string row has no value_double");
        }
        return m;
    }

    @Test
    void maps_for_every_snapshot_units() {
        for (SignalNameResolver.VssUnits units : SignalNameResolver.VssUnits.values()) {
            Map<Integer, Object> got = byId(stored(units, num(140, 2.0), num(181, 3.0), num(271, 1.0)));
            assertEquals("BEAM", got.get(140), units.name());
            assertEquals(43.0, (Double) got.get(181), 1e-9, units.name());
            assertEquals("START", got.get(271), units.name());
        }
    }

    @Test
    void string_value_is_string_data() {
        GenericRowData r = stored(SignalNameResolver.VssUnits.OLD, num(140, 0.0)).get(0);
        assertTrue(r.getField(5) instanceof StringData);
        assertEquals("OFF", r.getField(5).toString());
    }

    @Test
    void unmapped_value_is_not_stored() {
        Map<Integer, Object> got = byId(stored(SignalNameResolver.VssUnits.OLD,
                num(140, 9.0), num(194, 4.0), num(56, 2000.0)));
        assertEquals(Set.of(56), got.keySet(), "raw integers never stored under a value-map ID");
    }
}
