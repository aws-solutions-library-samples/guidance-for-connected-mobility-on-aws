// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import com.cms.telemetry.criticalevents.CriticalEventEngine;
import com.cms.telemetry.criticalevents.EngineHarness;
import com.cms.telemetry.criticalevents.EventRule;
import com.cms.telemetry.criticalevents.EventRuleSource;
import com.cms.telemetry.criticalevents.FixedRuleSource;
import com.cms.telemetry.criticalevents.FleetTypeLookup;
import com.cms.telemetry.criticalevents.InMemoryEpisodeStore;
import com.cms.telemetry.criticalevents.KnownPlaceLookup;
import com.cms.telemetry.criticalevents.PowertrainLookup;
import com.cms.telemetry.criticalevents.SignalCatalog;
import com.cms.telemetry.criticalevents.TestCatalog;
import org.apache.flink.api.common.ExecutionConfig;
import org.apache.flink.api.common.state.MapState;
import org.apache.flink.api.common.state.MapStateDescriptor;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.api.common.typeutils.TypeSerializer;
import org.apache.flink.configuration.MemorySize;
import org.apache.flink.contrib.streaming.state.EmbeddedRocksDBStateBackend;
import org.apache.flink.core.memory.DataOutputSerializer;
import org.apache.flink.runtime.state.KeyedStateBackend;
import org.apache.flink.runtime.state.VoidNamespace;
import org.apache.flink.runtime.state.VoidNamespaceSerializer;
import org.apache.flink.streaming.api.operators.AbstractStreamOperator;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Random;
import java.util.concurrent.ConcurrentHashMap;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

/**
 * Geofencing T5.2 (spec R3): load bound for the fence path. 500 cars, 50 fences each (40 scope-all + 10 per car;
 * circles and star-shaped polygons of 8-100 vertices; enter/exit on every fence, some dwell, speed and active-hours
 * rules), one reading per car per 15 s of car time, 60 readings per car, on the production state backend (RocksDB,
 * as on Managed Flink; 128 MB fixed memory so the harness doesn't flush the memtable on every write).
 *
 * <p>Two engines get the same records, alternating which goes first so machine noise lands on both: the stage 1/2
 * engine (stage 1 rules, no FenceSource; the baseline, since stage 2 has no measured budget) and the same engine with
 * the fences loaded. Only {@code processElement} is timed; the first 20 readings per car are warm-up. Measured:
 * per-record p50/p99 and per-car {@code fence-state} bytes (map key + POJO value + 8-byte TTL stamp per entry). The
 * max is printed, not bounded: the once-a-minute fence-list reload (5 040 rows) lands on one record, about 0.1 s.
 *
 * <p>Measured on the shared dev machine (2026-12-13, load average 15-20 on 12 cores), 20 000 records per engine, 9
 * runs: baseline p50 137-149 us, p99 180-330 us; fences p50 374-424 us (2.6-3.0x baseline), p99 1.1-2.1 ms;
 * fence-state 7.1 KB per car mean, 7.4 KB max (about 148 bytes per fence). Most of the fence path's cost is reading
 * and writing the 50 fence-state entries (Kryo for {@code openEventIds}), not geometry: with the polygon bounding-box
 * pre-check removed the fence p50 was 374 us, inside the noise, so this test can't see that mutation. With every fence
 * evaluated twice (state read, evaluate, state write) the fence p50 was 558-593 us, 4.1-4.2x baseline, and the ratio
 * bound failed in all 4 runs.
 */
public class FenceLoadTest {

    private static final int CARS = 500;
    private static final int ALL_FENCES = 40;
    private static final int CAR_FENCES = 10;
    private static final long INTERVAL_MS = 15_000L;
    /** Readings per car. 15 min of car time: every car has crossed fences and the fence list has reloaded. */
    private static final int TICKS = 60;
    /** Ticks dropped from the statistics: JIT warm-up, first fence load, every fence-state entry created. */
    private static final int WARMUP_TICKS = 20;
    private static final long T0 = 1_766_000_000_000L;   // 2025-12-17T19:33:20Z, a Wednesday
    private static final long LAG_MS = 500L;

    static final double MAX_P50_RATIO = 3.5;
    static final long MAX_P50_NS = 3_000_000L;
    static final long MAX_P99_NS = 10_000_000L;
    static final long MAX_FENCE_STATE_BYTES = 12 * 1024L;

    // Seattle-area box the cars drive in (about 28 km x 22 km).
    private static final double LAT_MIN = 47.50, LAT_MAX = 47.75;
    private static final double LNG_MIN = -122.45, LNG_MAX = -122.15;
    private static final double KM_PER_DEG_LAT = 111.0;
    private static final double KM_PER_DEG_LNG = 111.0 * Math.cos(Math.toRadians(47.6));

    /** Static registry so the (serializable) operator's scanner sees the test's rows. */
    static final class LoadScanner implements EventRuleSource.TableScanner {
        private static final long serialVersionUID = 1L;
        static final Map<String, List<Map<String, AttributeValue>>> FENCES = new ConcurrentHashMap<>();
        static final Map<String, List<Map<String, AttributeValue>>> RULES = new ConcurrentHashMap<>();
        final String id;
        LoadScanner(String id) { this.id = id; }
        @Override
        public List<Map<String, AttributeValue>> scanAll(String tableName) {
            return "rules".equals(tableName) ? RULES.get(id) : FENCES.get(id);
        }
    }

    // ── fixtures ─────────────────────────────────────────────────────────────

    private static AttributeValue s(String v) { return AttributeValue.builder().s(v).build(); }
    private static AttributeValue n(double v) { return AttributeValue.builder().n(String.valueOf(v)).build(); }
    private static AttributeValue l(List<AttributeValue> v) { return AttributeValue.builder().l(v).build(); }
    private static AttributeValue m(Map<String, AttributeValue> v) { return AttributeValue.builder().m(v).build(); }

    private static String vid(int i) { return String.format("LOAD-%03d", i); }

    private static AttributeValue rule(String type, String param, double value, boolean activeHours) {
        Map<String, AttributeValue> r = new LinkedHashMap<>();
        r.put("type", s(type));
        if (param != null) r.put(param, n(value));
        if (activeHours) {
            Map<String, AttributeValue> hours = new LinkedHashMap<>();
            hours.put("days", l(List.of(s("MON"), s("TUE"), s("WED"), s("THU"), s("FRI"))));
            hours.put("start", s("07:00"));
            hours.put("end", s("19:00"));
            r.put("active_hours", m(hours));
        }
        return m(r);
    }

    /**
     * One fence: even index a circle (0.5-3 km), odd a star-shaped polygon (8-100 vertices, every fifth one 100).
     * enter + exit always; every third adds dwell 5 min, every fourth speed 50 km/h, every fifth gates enter to
     * weekday 07:00-19:00 America/Los_Angeles.
     */
    private static Map<String, AttributeValue> fence(String gf, String scope, String vehicleId, int k,
                                                     double lat, double lng, Random rnd) {
        Map<String, AttributeValue> item = new LinkedHashMap<>();
        item.put("geofenceId", s(gf));
        item.put("schemaVersion", AttributeValue.builder().n("2").build());
        item.put("scope", s(scope));
        if (vehicleId != null) item.put("vehicleId", s(vehicleId));
        item.put("name", s("Load " + gf));
        double rKm = 0.5 + 2.5 * rnd.nextDouble();
        if (k % 2 == 0) {
            item.put("shape", s("circle"));
            item.put("centerLat", n(lat));
            item.put("centerLng", n(lng));
            item.put("radiusKm", n(rKm));
        } else {
            int verts = (k % 5 == 1) ? 100 : 8 + rnd.nextInt(93);
            List<AttributeValue> poly = new ArrayList<>();
            for (int v = 0; v < verts; v++) {
                double a = 2 * Math.PI * v / verts;
                double rr = rKm * (0.6 + 0.4 * rnd.nextDouble());
                poly.add(l(List.of(n(lat + rr * Math.sin(a) / KM_PER_DEG_LAT),
                        n(lng + rr * Math.cos(a) / KM_PER_DEG_LNG))));
            }
            item.put("shape", s("polygon"));
            item.put("polygon", l(poly));
        }
        List<AttributeValue> rules = new ArrayList<>();
        boolean gated = k % 5 == 0;
        rules.add(rule("enter", null, 0, gated));
        rules.add(rule("exit", null, 0, false));
        if (k % 3 == 0) rules.add(rule("dwell", "minutes", 5, false));
        if (k % 4 == 0) rules.add(rule("speed", "limit_kph", 50, false));
        item.put("rules", l(rules));
        if (gated) item.put("timezone", s("America/Los_Angeles"));
        item.put("active", AttributeValue.builder().bool(true).build());
        item.put("createdAt", s(String.format("2026-11-01T%02d:%02d:00+00:00", k / 60, k % 60)));
        item.put("version", AttributeValue.builder().n("1").build());
        return item;
    }

    private static List<Map<String, AttributeValue>> fences(double[][] carStart) {
        Random rnd = new Random(42);
        List<Map<String, AttributeValue>> rows = new ArrayList<>();
        for (int k = 0; k < ALL_FENCES; k++) {
            rows.add(fence(String.format("gf-all-%02d", k), "all", null, k,
                    LAT_MIN + (LAT_MAX - LAT_MIN) * rnd.nextDouble(),
                    LNG_MIN + (LNG_MAX - LNG_MIN) * rnd.nextDouble(), rnd));
        }
        for (int c = 0; c < CARS; c++) {
            for (int k = 0; k < CAR_FENCES; k++) {
                double dLat = (rnd.nextDouble() - 0.5) * 10 / KM_PER_DEG_LAT;   // within 5 km of the car's start
                double dLng = (rnd.nextDouble() - 0.5) * 10 / KM_PER_DEG_LNG;
                rows.add(fence(String.format("gf-%s-%02d", vid(c), k), "vehicle", vid(c), ALL_FENCES + k,
                        carStart[c][0] + dLat, carStart[c][1] + dLng, rnd));
            }
        }
        return rows;
    }

    /** The six D8 catalog rows (seed_critical_events.py values), all enabled. */
    private static List<Map<String, AttributeValue>> catalogRows() {
        String[][] spec = {
            {"critical_event.geofence_enter", "enter", "info", "record", "fleet", null, null, null},
            {"critical_event.geofence_exit", "exit", "info", "record", "fleet", null, null, null},
            {"critical_event.geofence_dwell", "dwell", "info", "record", "fleet", "minutes", "5", "1440"},
            {"critical_event.geofence_speed", "speed", "high", "notice", "driver", "limit_kph", "5", "130"},
            {"critical_event.geofence_missed_arrival", "arrival", "info", "record", "fleet", "window_minutes", "1",
                    "720"},
            {"critical_event.vehicle_moved", null, "high", "notice", "owner_or_fleet", null, null, null},
        };
        List<Map<String, AttributeValue>> rows = new ArrayList<>();
        for (String[] r : spec) {
            Map<String, AttributeValue> row = new LinkedHashMap<>();
            row.put("event_id", s(r[0]));
            row.put("kind", s("event"));
            row.put("family", s("geofence"));
            row.put("severity", s(r[2]));
            row.put("delivery", s(r[3]));
            row.put("addressee", s(r[4]));
            if (r[1] != null) row.put("fence_rule", s(r[1]));
            Map<String, AttributeValue> pb = new LinkedHashMap<>();
            if (r[5] != null) {
                pb.put(r[5], m(Map.of("min", AttributeValue.builder().n(r[6]).build(),
                        "max", AttributeValue.builder().n(r[7]).build())));
            }
            row.put("param_bounds", m(pb));
            row.put("enabled", AttributeValue.builder().bool(true).build());
            rows.add(row);
        }
        return rows;
    }

    /** Test catalog plus ignition (60) and speed (66, mph), the signals the fence and moved paths read. */
    private static SignalCatalog catalog() {
        List<SignalCatalog.Entry> e = new ArrayList<>(TestCatalog.entries());
        e.add(new SignalCatalog.Entry(60, "ignitionOn", List.of(), "bool", null, "Vehicle.CMS.Powertrain.IgnitionOn"));
        e.add(new SignalCatalog.Entry(66, "speed", List.of(), "mph", null, "Vehicle.Speed"));
        return SignalCatalog.of(e);
    }

    // ── the two engines ──────────────────────────────────────────────────────

    private static final class Run implements AutoCloseable {
        final String id;
        final InMemoryEpisodeStore store;
        final KeyedOneInputStreamOperatorTestHarness<String, String, String> h;
        final long[] nanos = new long[CARS * (TICKS - WARMUP_TICKS)];
        int count;

        Run(String id, boolean withFences, List<Map<String, AttributeValue>> fenceRows, List<EventRule> rules)
                throws Exception {
            this.id = id;
            store = InMemoryEpisodeStore.register(id);
            FixedRuleSource.set(id, catalog(), rules);
            FenceSource fences = null;
            if (withFences) {
                LoadScanner.FENCES.put(id, fenceRows);
                LoadScanner.RULES.put(id, catalogRows());
                fences = FenceSource.reloadingBounds("fences", new LoadScanner(id), "rules",
                com.cms.telemetry.criticalevents.geofence.FenceSource.DirectExecutor.INSTANCE);
            }
            CriticalEventEngine engine = new CriticalEventEngine(FixedRuleSource.ref(id),
                    InMemoryEpisodeStore.factory(id), (PowertrainLookup.Source) v -> null, (KnownPlaceLookup) null,
                    fences, (FleetTypeLookup) null);
            h = new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(engine),
                    CriticalEventEngine.VEHICLE_ID, Types.STRING);
            EmbeddedRocksDBStateBackend rocks = new EmbeddedRocksDBStateBackend();
            rocks.getMemoryConfiguration().setFixedMemoryPerSlot(MemorySize.parse("128mb"));
            h.setStateBackend(rocks);
            h.open();
        }

        void feed(String json, long procMs, boolean measured) throws Exception {
            h.setStateTtlProcessingTime(procMs);
            h.setProcessingTime(procMs);
            long t = System.nanoTime();
            h.processElement(json, procMs);
            long d = System.nanoTime() - t;
            if (measured) nanos[count++] = d;
        }

        long pct(double p) {
            long[] sorted = Arrays.copyOf(nanos, count);
            Arrays.sort(sorted);
            return sorted[Math.min(count - 1, (int) Math.floor(p * count))];
        }

        /** Mean and max fence-state bytes per car (map key + POJO value + 8-byte TTL stamp per entry), fewest entries. */
        long[] fenceStateBytes() throws Exception {
            AbstractStreamOperator<?> op = (AbstractStreamOperator<?>) h.getOperator();
            KeyedStateBackend<String> kb = op.getKeyedStateBackend();
            MapStateDescriptor<String, FenceState> d = FenceState.descriptor();
            d.initializeSerializerUnlessSet(new ExecutionConfig());
            TypeSerializer<String> ks = d.getKeySerializer();
            TypeSerializer<FenceState> vs = d.getValueSerializer();
            long total = 0, max = 0, minEntries = Long.MAX_VALUE;
            DataOutputSerializer out = new DataOutputSerializer(4096);
            for (int c = 0; c < CARS; c++) {
                kb.setCurrentKey(vid(c));
                MapState<String, FenceState> ms = kb.getPartitionedState(VoidNamespace.INSTANCE,
                        VoidNamespaceSerializer.INSTANCE, d);
                long bytes = 0, entries = 0;
                for (Map.Entry<String, FenceState> e : ms.entries()) {
                    out.clear();
                    ks.serialize(e.getKey(), out);
                    vs.serialize(e.getValue(), out);
                    bytes += out.length() + 8;
                    entries++;
                }
                minEntries = Math.min(minEntries, entries);
                total += bytes;
                max = Math.max(max, bytes);
            }
            return new long[]{total / CARS, max, minEntries};
        }

        int opened() {
            return store.calls.getOrDefault("open", 0);
        }

        @Override
        public void close() throws Exception {
            h.close();
        }
    }

    // ── the test ─────────────────────────────────────────────────────────────

    @Test
    public void fivehundredCarsFiftyFencesStayInsideTheBound() throws Exception {
        long wall = System.nanoTime();
        Random rnd = new Random(7);
        double[][] pos = new double[CARS][2];
        double[] heading = new double[CARS];
        double[] mph = new double[CARS];
        boolean[] parked = new boolean[CARS];
        for (int c = 0; c < CARS; c++) {
            pos[c][0] = LAT_MIN + (LAT_MAX - LAT_MIN) * rnd.nextDouble();
            pos[c][1] = LNG_MIN + (LNG_MAX - LNG_MIN) * rnd.nextDouble();
            heading[c] = 2 * Math.PI * rnd.nextDouble();
            parked[c] = c % 10 == 9;                      // 50 parked cars, ignition off
            mph[c] = parked[c] ? 0.0 : 20 + 35 * rnd.nextDouble();
        }
        List<Map<String, AttributeValue>> rows = fences(pos);
        assertEquals(ALL_FENCES + CARS * CAR_FENCES, rows.size());
        List<EventRule> rules = EngineHarness.stage1Rules();

        try (Run base = new Run("load-baseline", false, null, rules);
             Run fence = new Run("load-fences", true, rows, rules)) {
            for (int tick = 0; tick < TICKS; tick++) {
                boolean measured = tick >= WARMUP_TICKS;
                for (int c = 0; c < CARS; c++) {
                    long car = T0 + tick * INTERVAL_MS + c * 20L;   // cars spread across the 15 s
                    if (!parked[c]) {
                        heading[c] += (rnd.nextDouble() - 0.5) * 0.6;
                        double km = mph[c] * 1.609344 * INTERVAL_MS / 3_600_000.0;
                        pos[c][0] += km * Math.sin(heading[c]) / KM_PER_DEG_LAT;
                        pos[c][1] += km * Math.cos(heading[c]) / KM_PER_DEG_LNG;
                        if (pos[c][0] < LAT_MIN || pos[c][0] > LAT_MAX || pos[c][1] < LNG_MIN || pos[c][1] > LNG_MAX) {
                            heading[c] += Math.PI;                 // turn back into the box
                            pos[c][0] = Math.max(LAT_MIN, Math.min(LAT_MAX, pos[c][0]));
                            pos[c][1] = Math.max(LNG_MIN, Math.min(LNG_MAX, pos[c][1]));
                        }
                    }
                    String json = EngineHarness.tires(vid(c), car, 32, 32, 32, 32)
                            .put("tire_temp_fl", 90).put("tire_temp_fr", 90)
                            .put("tire_temp_rl", 90).put("tire_temp_rr", 90).put("coolant_temp", 195)
                            .put("lat", pos[c][0]).put("lng", pos[c][1])
                            .put("ignitionOn", parked[c] ? 0.0 : 1.0).put("speed", mph[c]).json();
                    long proc = car + LAG_MS;
                    if ((tick + c) % 2 == 0) {
                        base.feed(json, proc, measured);
                        fence.feed(json, proc, measured);
                    } else {
                        fence.feed(json, proc, measured);
                        base.feed(json, proc, measured);
                    }
                }
            }
            long[] fenceBytes = fence.fenceStateBytes();
            long[] baseFenceBytes = base.fenceStateBytes();

            Stats b = new Stats(base.pct(0.50), base.pct(0.99));
            Stats f = new Stats(fence.pct(0.50), fence.pct(0.99));
            System.out.printf("FenceLoadTest: %d records/engine measured (%d cars x %d ticks after %d warm-up)%n",
                    fence.count, CARS, TICKS - WARMUP_TICKS, WARMUP_TICKS);
            System.out.printf("FenceLoadTest: baseline p50 %.1f us p99 %.1f us; fences p50 %.1f us p99 %.1f us%n",
                    b.p50 / 1e3, b.p99 / 1e3, f.p50 / 1e3, f.p99 / 1e3);
            System.out.printf("FenceLoadTest: max baseline %.1f us, fences %.1f us (a fence-list reload of %d rows "
                    + "lands on one record a minute)%n", base.pct(1.0) / 1e3, fence.pct(1.0) / 1e3, rows.size());
            System.out.printf("FenceLoadTest: fence-state bytes/car mean %d max %d; baseline max %d%n",
                    fenceBytes[0], fenceBytes[1], baseFenceBytes[1]);
            System.out.printf("FenceLoadTest: fence episodes opened %d, baseline opened %d, wall %.1f s%n",
                    fence.opened(), base.opened(), (System.nanoTime() - wall) / 1e9);

            // the load actually exercised the fence path, and only in the fence engine
            assertTrue("fence episodes opened", fence.opened() > 100);
            assertEquals("baseline holds no fence-state", 0, baseFenceBytes[1]);
            assertEquals("every car holds 50 fence-state entries", 50, fenceBytes[2]);
            assertBound(b, f, fenceBytes);
        }
    }

    private static final class Stats {
        final long p50, p99;
        Stats(long p50, long p99) { this.p50 = p50; this.p99 = p99; }
    }

    /**
     * Fence p50 at most 3.5x the baseline p50 measured in the same run: measured 2.6-3.0x (17% headroom over 3.0x),
     * every fence evaluated twice 4.1-4.2x, so the bound sits between them. Relative, because absolute times on a
     * shared machine move with its load and both engines are measured interleaved.
     *
     * <p>Absolute ceilings, for a baseline that itself gets slow: at one reading per 15 s, a subtask holding all 500
     * cars gets 33 records/s, 30 ms per record. Fence p50 at most 3 ms (10% of that) and p99 at most 10 ms (a third of
     * it; measured p99 1.1-2.1 ms, about 5x headroom for noise).
     *
     * <p>fence-state at most 12 KB per car (measured max 7.4 KB, 60% headroom): 6 MB per subtask for 500 cars. The
     * size doesn't depend on machine load; the bound catches state growing per fence (e.g. a row copied into state).
     */
    private static void assertBound(Stats b, Stats f, long[] fenceBytes) {
        double ratio = (double) f.p50 / b.p50;
        String m = String.format("fences p50 %.1f us p99 %.1f us, baseline p50 %.1f us (ratio %.2f)",
                f.p50 / 1e3, f.p99 / 1e3, b.p50 / 1e3, ratio);
        System.out.println("FenceLoadTest: " + m);
        // The ratio bound has ~17% headroom on a loaded machine: asserted only on request
        // (-Dgeofencing.loadTiming=true, T5.2's Verify), so it can't flake every window's full `mvn test`.
        // The absolute ceilings and the state bound below hold with wide margins and always run.
        if (Boolean.getBoolean("geofencing.loadTiming")) {
            assertTrue("fence p50 > 3.5x baseline p50: " + m, ratio <= MAX_P50_RATIO);
        }
        assertTrue("fence p50 > 3 ms: " + m, f.p50 <= MAX_P50_NS);
        assertTrue("fence p99 > 10 ms: " + m, f.p99 <= MAX_P99_NS);
        assertTrue("fence-state > 12 KB per car: max " + fenceBytes[1], fenceBytes[1] <= MAX_FENCE_STATE_BYTES);
    }
}
