package com.cms.telemetry;

import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import static org.junit.Assert.*;

/**
 * {@link SignalCatalogLoader#buildMaps}: a catalog row is mapped only under its own numeric
 * {@code signal_id}. A row without one is skipped, never given its scan position as an ID
 * (issues/2026-12-07-signal-catalog-positional-id-collision).
 */
public class SignalCatalogLoaderIdTest {

    private static Map<String, AttributeValue> row(String name, String jsonField, AttributeValue signalId,
                                                   String vssPath) {
        Map<String, AttributeValue> m = new HashMap<>();
        m.put("signal_name", AttributeValue.builder().s(name).build());
        if (jsonField != null) m.put("json_field", AttributeValue.builder().s(jsonField).build());
        if (signalId != null) m.put("signal_id", signalId);
        if (vssPath != null) m.put("vss_path", AttributeValue.builder().s(vssPath).build());
        m.put("unit", AttributeValue.builder().s("u").build());
        m.put("data_type", AttributeValue.builder().s("float").build());
        return m;
    }

    private static AttributeValue n(String v) {
        return AttributeValue.builder().n(v).build();
    }

    /** Id-less row scanned FIRST: its old positional ID "1" equals the real row's ID 1. */
    @Test
    public void idlessRowAtPositionOfRealIdDoesNotTakeOverRealSlot_idlessFirst() {
        List<Map<String, AttributeValue>> items = new ArrayList<>();
        items.add(row("DEFLevel", "def_level", null, null));                       // position 1
        items.add(row("Speed", "speed", n("1"), "Vehicle.Speed"));                 // real ID 1

        SignalCatalogLoader.Maps maps = SignalCatalogLoader.buildMaps(items);

        assertNull("an id-less row must not be mapped at all", maps.fieldToId.get("def_level"));
        assertEquals("1", maps.fieldToId.get("speed"));
        assertEquals("speed|Vehicle.Speed|u|float", maps.idMeta.get("1"));
        assertEquals(List.of("DEFLevel"), maps.skipped);
    }

    /** Id-less row scanned LAST: the old code replaced the real row's reverse entry (last write wins). */
    @Test
    public void idlessRowAtPositionOfRealIdDoesNotTakeOverRealSlot_idlessLast() {
        List<Map<String, AttributeValue>> items = new ArrayList<>();
        items.add(row("Speed", "speed", n("2"), "Vehicle.Speed"));                 // position 1, real ID 2
        items.add(row("FuelPressure", "fuel_pressure", null, null));               // position 2

        SignalCatalogLoader.Maps maps = SignalCatalogLoader.buildMaps(items);

        assertEquals("speed|Vehicle.Speed|u|float", maps.idMeta.get("2"));
        assertEquals(Map.of("speed", "2"), maps.fieldToId);
        assertEquals(Map.of("2", "speed|Vehicle.Speed|u|float"), maps.idMeta);
        assertEquals(List.of("FuelPressure"), maps.skipped);
    }

    /** No ID in either map is a scan position: every mapped ID is some row's own signal_id. */
    @Test
    public void everyMappedIdIsARowsOwnSignalId() {
        List<Map<String, AttributeValue>> items = new ArrayList<>();
        for (int i = 1; i <= 9; i++) items.add(row("NoId" + i, "noid_" + i, null, null));
        items.add(row("Odometer", "odometer", n("243"), "Vehicle.TraveledDistance"));
        items.add(row("Lat", "lat", n("219"), "Vehicle.CurrentLocation.Latitude"));

        SignalCatalogLoader.Maps maps = SignalCatalogLoader.buildMaps(items);

        assertEquals(Map.of("odometer", "243", "lat", "219"), maps.fieldToId);
        assertEquals(java.util.Set.of("243", "219"), maps.idMeta.keySet());
        assertEquals(9, maps.skipped.size());
    }

    /** signal_id stored as a string, a fraction, a negative or garbage is not a usable ID. */
    @Test
    public void nonNumericOrInvalidSignalIdIsSkipped() {
        List<Map<String, AttributeValue>> items = new ArrayList<>();
        items.add(row("StrId", "str_id", AttributeValue.builder().s("5").build(), "Vehicle.A"));
        items.add(row("Frac", "frac", n("5.5"), "Vehicle.B"));
        items.add(row("Neg", "neg", n("-5"), "Vehicle.C"));
        items.add(row("Junk", "junk", n("abc"), "Vehicle.D"));
        items.add(row("Ok", "ok", n("5"), "Vehicle.E"));

        SignalCatalogLoader.Maps maps = SignalCatalogLoader.buildMaps(items);

        assertEquals(Map.of("ok", "5"), maps.fieldToId);
        assertEquals("ok|Vehicle.E|u|float", maps.idMeta.get("5"));
        assertEquals(List.of("StrId", "Frac", "Neg", "Junk"), maps.skipped);
    }

    /** Alias rows that share one real ID still both map to it (the actuator alias pattern). */
    @Test
    public void aliasRowsSharingARealIdBothMap() {
        List<Map<String, AttributeValue>> items = new ArrayList<>();
        items.add(row("ChargeDoorOpen", "charge_door_open", n("130"), "Vehicle.Powertrain.TractionBattery.Charging.ChargingPort.AnyPosition.IsFlapOpen"));
        items.add(row("ChargeDoorOpen_JsonAlias", "chargeDoorOpen", n("130"), "Vehicle.Powertrain.TractionBattery.Charging.ChargingPort.AnyPosition.IsFlapOpen"));

        SignalCatalogLoader.Maps maps = SignalCatalogLoader.buildMaps(items);

        assertEquals("130", maps.fieldToId.get("charge_door_open"));
        assertEquals("130", maps.fieldToId.get("chargeDoorOpen"));
        assertTrue(maps.skipped.isEmpty());
    }

    /** A row without a json_field is ignored and not reported as skipped (it was never mapped). */
    @Test
    public void rowWithoutJsonFieldIsIgnoredNotSkipped() {
        List<Map<String, AttributeValue>> items = new ArrayList<>();
        items.add(row("YawRate", null, null, null));
        items.add(row("Speed", "speed", n("1"), "Vehicle.Speed"));

        SignalCatalogLoader.Maps maps = SignalCatalogLoader.buildMaps(items);

        assertEquals(Map.of("speed", "1"), maps.fieldToId);
        assertTrue(maps.skipped.isEmpty());
    }
}
