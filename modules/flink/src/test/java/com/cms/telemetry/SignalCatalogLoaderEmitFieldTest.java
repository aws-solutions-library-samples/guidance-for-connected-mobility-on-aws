package com.cms.telemetry;

import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.util.*;

import static org.junit.Assert.*;

/**
 * {@code signal_catalog:reverse} for a merged ID is its emit row's meta, whatever the scan order
 * (spec 2026-12-07-vss-6-1-signal-alignment D10, task D2.2). {@code signal_catalog:map} keeps every
 * row's {@code json_field}, so a producer of a retired field still maps to the canonical ID.
 *
 * <p>Mutation log (D2.2):
 * <pre>
 * (L1) buildMaps ignores emit_json_field (last row scanned wins) → reverseMetaIsEmitRow_* fails
 *      for the orders where an alias row is scanned last
 * </pre>
 */
public class SignalCatalogLoaderEmitFieldTest {

    private static Map<String, AttributeValue> row(String field, String id, String emit, boolean alias) {
        Map<String, AttributeValue> m = new HashMap<>();
        m.put("json_field", AttributeValue.builder().s(field).build());
        m.put("signal_id", AttributeValue.builder().n(id).build());
        m.put("vss_path", AttributeValue.builder().s("Vehicle.Cabin.HVAC.AmbientAirTemperature").build());
        m.put("unit", AttributeValue.builder().s("celsius").build());
        m.put("data_type", AttributeValue.builder().s("float").build());
        if (emit != null) m.put("emit_json_field", AttributeValue.builder().s(emit).build());
        if (alias) m.put("alias_of_signal_id", AttributeValue.builder().n(id).build());
        return m;
    }

    private static final Map<String, AttributeValue> PRIMARY = row("cabin_temp", "175", "cabin_temp", false);
    private static final Map<String, AttributeValue> ALIAS_A = row("hvacCabinTemp", "175", null, true);
    private static final Map<String, AttributeValue> ALIAS_B = row("cabin_temp_actual", "175", null, true);

    private static void assertEmitRow(List<Map<String, AttributeValue>> items) {
        SignalCatalogLoader.Maps maps = SignalCatalogLoader.buildMaps(items);
        assertEquals("reverse meta for 175 is the emit row's",
                "cabin_temp|Vehicle.Cabin.HVAC.AmbientAirTemperature|celsius|float", maps.idMeta.get("175"));
        assertEquals(1, maps.idMeta.size());
        for (String f : List.of("cabin_temp", "hvacCabinTemp", "cabin_temp_actual")) {
            assertEquals("fieldToId[" + f + "]", "175", maps.fieldToId.get(f));
        }
        assertEquals(3, maps.fieldToId.size());
        assertTrue(maps.skipped.isEmpty());
    }

    @Test
    public void reverseMetaIsEmitRow_primaryFirst() {
        assertEmitRow(List.of(PRIMARY, ALIAS_A, ALIAS_B));
    }

    @Test
    public void reverseMetaIsEmitRow_primaryLast() {
        assertEmitRow(List.of(ALIAS_A, ALIAS_B, PRIMARY));
    }

    @Test
    public void reverseMetaIsEmitRow_primaryMiddle() {
        assertEmitRow(List.of(ALIAS_A, PRIMARY, ALIAS_B));
    }

    /** Without emit_json_field the last row scanned wins, as before. */
    @Test
    public void withoutEmitField_lastRowWins() {
        Map<String, AttributeValue> p = row("remote_start_active", "265", null, false);
        Map<String, AttributeValue> a = row("remoteStartActive", "265", null, true);
        assertTrue(SignalCatalogLoader.buildMaps(List.of(p, a)).idMeta.get("265").startsWith("remoteStartActive|"));
        assertTrue(SignalCatalogLoader.buildMaps(List.of(a, p)).idMeta.get("265").startsWith("remote_start_active|"));
    }
}
