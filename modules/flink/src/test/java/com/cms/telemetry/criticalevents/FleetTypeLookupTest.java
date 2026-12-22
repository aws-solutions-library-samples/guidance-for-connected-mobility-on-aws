// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.junit.Test;

import java.io.ByteArrayOutputStream;
import java.io.ObjectOutputStream;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;

import static org.junit.Assert.*;

/** T4.1c: D8 owner_or_fleet resolution from attributes.fleetType. Expected values are literals. */
public class FleetTypeLookupTest {

    private static FleetTypeLookup lookup(FleetTypeLookup.Getter g, AtomicLong clock) {
        return new FleetTypeLookup("cms-test-storage-vehicles", "us-west-2", g, clock::get);
    }

    @Test
    public void oemOwnerCarIsOwner() {
        FleetTypeLookup.Resolution r = lookup(v -> "oem-owner", new AtomicLong(0)).resolve("V1");
        assertEquals("owner", r.addressee);
        assertFalse(r.unresolved);
    }

    @Test
    public void oemOwnerIsExactMatchOnly() {
        // review g4 S4: AVX compares == "oem-owner"; any other spelling is a fleet car (resolved, not unresolved)
        for (String raw : new String[]{"OEM-Owner", " oem-owner ", "  OEM-Owner ", "oem-owner "}) {
            FleetTypeLookup.Resolution r = lookup(v -> raw, new AtomicLong(0)).resolve("V1");
            assertEquals(raw, "fleet", r.addressee);
            assertFalse(raw, r.unresolved);
        }
    }

    @Test
    public void rentalCarIsFleetAndResolved() {
        FleetTypeLookup.Resolution r = lookup(v -> "rental", new AtomicLong(0)).resolve("V1");
        assertEquals("fleet", r.addressee);
        assertFalse(r.unresolved);
    }

    @Test
    public void commercialCarIsFleetAndResolved() {
        FleetTypeLookup.Resolution r = lookup(v -> "commercial", new AtomicLong(0)).resolve("V1");
        assertEquals("fleet", r.addressee);
        assertFalse(r.unresolved);
    }

    @Test
    public void missingFleetTypeIsFleetAndUnresolved() {
        FleetTypeLookup.Resolution r = lookup(v -> null, new AtomicLong(0)).resolve("V1");
        assertEquals("fleet", r.addressee);
        assertTrue(r.unresolved);
        FleetTypeLookup.Resolution blank = lookup(v -> "  ", new AtomicLong(0)).resolve("V1");
        assertEquals("fleet", blank.addressee);
        assertTrue(blank.unresolved);
    }

    @Test
    public void readErrorIsFleetAndUnresolved() {
        FleetTypeLookup.Resolution r = lookup(v -> { throw new RuntimeException("throttled"); },
                new AtomicLong(0)).resolve("V1");
        assertEquals("fleet", r.addressee);
        assertTrue(r.unresolved);
    }

    @Test
    public void neverReturnsOwnerOrFleet() {
        assertEquals("fleet", lookup(v -> "owner_or_fleet", new AtomicLong(0)).resolve("V1").addressee);
        assertEquals("fleet", lookup(v -> "x", new AtomicLong(0)).resolve(null).addressee);
    }

    @Test
    public void cacheHitInsideTtlMakesNoSecondCall() {
        AtomicInteger calls = new AtomicInteger();
        AtomicLong clock = new AtomicLong(1_000L);
        FleetTypeLookup l = lookup(v -> { calls.incrementAndGet(); return "oem-owner"; }, clock);
        assertEquals("owner", l.resolve("V1").addressee);
        clock.addAndGet(10 * 60 * 1000L - 1);
        assertEquals("owner", l.resolve("V1").addressee);
        assertEquals(1, calls.get());
        clock.addAndGet(1);
        l.resolve("V1");
        assertEquals("re-read after 10 min", 2, calls.get());
    }

    @Test
    public void cacheIsPerCar() {
        AtomicInteger calls = new AtomicInteger();
        FleetTypeLookup l = lookup(v -> { calls.incrementAndGet(); return "V1".equals(v) ? "oem-owner" : "rental"; },
                new AtomicLong(0));
        assertEquals("owner", l.resolve("V1").addressee);
        assertEquals("fleet", l.resolve("V2").addressee);
        assertEquals(2, calls.get());
    }

    @Test
    public void failedReadIsRetriedAfterOneMinute() {
        AtomicInteger calls = new AtomicInteger();
        AtomicLong clock = new AtomicLong(0);
        FleetTypeLookup l = lookup(v -> { calls.incrementAndGet(); throw new RuntimeException("down"); }, clock);
        l.resolve("V1");
        clock.addAndGet(59_999L);
        l.resolve("V1");
        assertEquals(1, calls.get());
        clock.addAndGet(1);
        l.resolve("V1");
        assertEquals(2, calls.get());
    }

    @Test
    public void productionLookupIsSerializable() throws Exception {
        try (ObjectOutputStream out = new ObjectOutputStream(new ByteArrayOutputStream())) {
            out.writeObject(new FleetTypeLookup("cms-test-storage-vehicles", "us-west-2"));
        }
    }
}
