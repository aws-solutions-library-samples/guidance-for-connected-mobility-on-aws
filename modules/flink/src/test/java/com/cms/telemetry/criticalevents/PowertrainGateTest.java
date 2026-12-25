// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.apache.flink.util.InstantiationUtil;
import org.junit.Test;

import java.util.HashMap;
import java.util.Map;
import java.util.concurrent.atomic.AtomicInteger;

import static org.junit.Assert.*;

/**
 * Lookup-level tests for {@link PowertrainLookup} (spec D5): the model manifest's {@code powertrain}
 * wins over the registry {@code fuelType}; the registry is read only for a car with no model or no
 * manifest row. Expected values are literals here, never read from the code under test.
 */
public class PowertrainGateTest {

    private static final AtomicInteger VEHICLE_READS = new AtomicInteger();
    private static final AtomicInteger MANIFEST_READS = new AtomicInteger();

    /** vehicleId → vehicle row attributes (modelManifestName, modelManifestVersion, fuelType). */
    private static final Map<String, Map<String, String>> VEHICLES = new HashMap<>();
    /** "name#version" → manifest powertrain. */
    private static final Map<String, String> MANIFESTS = new HashMap<>();

    static {
        VEHICLES.put("V-MISTRAL", row("MERIDIAN-MISTRAL", "1", "electric"));   // manifest ICE_GASOLINE vs registry electric
        VEHICLES.put("V-SIROCCO", row("MERIDIAN-SIROCCO", "1", null));
        VEHICLES.put("V-AZIMUTH", row("MERIDIAN-AZIMUTH", "1", "gasoline"));
        VEHICLES.put("V-WINDROSE", row("MERIDIAN-WINDROSE", "1", "gasoline"));
        VEHICLES.put("V-NOMODEL-EV", row(null, null, "BEV"));
        VEHICLES.put("V-NOMODEL-HYB", row(null, null, " Hybrid "));
        VEHICLES.put("V-NOMODEL-GAS", row(null, null, "diesel"));
        VEHICLES.put("V-NOROW-EV", row("MERIDIAN-UNKNOWN", "1", "ev"));      // model named, no manifest row
        VEHICLES.put("V-UNKNOWN", row(null, null, null));
        MANIFESTS.put("MERIDIAN-MISTRAL#1", "ICE_GASOLINE");
        MANIFESTS.put("MERIDIAN-SIROCCO#1", "ICE_DIESEL");
        MANIFESTS.put("MERIDIAN-AZIMUTH#1", "HYBRID");
        MANIFESTS.put("MERIDIAN-WINDROSE#1", "EV");
    }

    private static Map<String, String> row(String model, String version, String fuelType) {
        Map<String, String> m = new HashMap<>();
        if (model != null) m.put("modelManifestName", model);
        if (version != null) m.put("modelManifestVersion", version);
        if (fuelType != null) m.put("fuelType", fuelType);
        return m;
    }

    private static PowertrainLookup lookup() {
        VEHICLE_READS.set(0);
        MANIFEST_READS.set(0);
        return new PowertrainLookup("cms-test-storage-vehicles", "cms-test-model-manifest", "us-west-2",
                vid -> { VEHICLE_READS.incrementAndGet(); return VEHICLES.get(vid); },
                (name, version) -> { MANIFEST_READS.incrementAndGet(); return MANIFESTS.get(name + "#" + version); });
    }

    @Test
    public void manifestWinsOverRegistry() {
        assertEquals("ICE", lookup().powertrainOf("V-MISTRAL"));   // registry says electric
        assertEquals("EV", lookup().powertrainOf("V-WINDROSE"));   // registry says gasoline
    }

    @Test
    public void iceGasolineAndDieselMapToIce() {
        assertEquals("ICE", lookup().powertrainOf("V-MISTRAL"));
        assertEquals("ICE", lookup().powertrainOf("V-SIROCCO"));
    }

    @Test
    public void hybridManifestMapsToHybrid() {
        assertEquals("HYBRID", lookup().powertrainOf("V-AZIMUTH"));
    }

    @Test
    public void noModel_usesRegistry() {
        assertEquals("EV", lookup().powertrainOf("V-NOMODEL-EV"));
        assertEquals("HYBRID", lookup().powertrainOf("V-NOMODEL-HYB"));
        assertEquals("ICE", lookup().powertrainOf("V-NOMODEL-GAS"));
    }

    @Test
    public void noManifestRow_usesRegistry() {
        assertEquals("EV", lookup().powertrainOf("V-NOROW-EV"));
    }

    @Test
    public void unknownOnBoth_returnsNull() {
        assertNull(lookup().powertrainOf("V-UNKNOWN"));
        assertNull(lookup().powertrainOf("V-NO-SUCH-ROW"));
        assertNull(lookup().powertrainOf(null));
    }

    @Test
    public void cacheHit_doesNotReRead() {
        PowertrainLookup l = lookup();
        assertEquals("ICE", l.powertrainOf("V-MISTRAL"));
        assertEquals("ICE", l.powertrainOf("V-MISTRAL"));
        assertEquals("ICE", l.powertrainOf("V-MISTRAL"));
        assertEquals(1, VEHICLE_READS.get());
        assertEquals(1, MANIFEST_READS.get());
    }

    @Test
    public void readFailure_returnsNullNotThrow() {
        PowertrainLookup l = new PowertrainLookup("t", "m", "us-west-2",
                vid -> { throw new RuntimeException("boom"); }, (n, v) -> null);
        assertNull(l.powertrainOf("V1"));
    }

    @Test
    public void flinkSerializationRoundTrip() throws Exception {
        PowertrainLookup prod = new PowertrainLookup("cms-test-storage-vehicles", "cms-test-model-manifest", "us-west-2");
        PowertrainLookup back = InstantiationUtil.deserializeObject(
                InstantiationUtil.serializeObject(prod), getClass().getClassLoader());
        assertNotNull(back);

        PowertrainLookup injected = lookup();
        injected.powertrainOf("V-MISTRAL"); // populate transient cache before serializing
        PowertrainLookup back2 = InstantiationUtil.deserializeObject(
                InstantiationUtil.serializeObject(injected), getClass().getClassLoader());
        assertEquals("ICE", back2.powertrainOf("V-MISTRAL"));
        PowertrainLookup.Source src = InstantiationUtil.deserializeObject(
                InstantiationUtil.serializeObject(injected.asSource()), getClass().getClassLoader());
        assertEquals("ICE", src.powertrainOf("V-MISTRAL"));
    }
}
