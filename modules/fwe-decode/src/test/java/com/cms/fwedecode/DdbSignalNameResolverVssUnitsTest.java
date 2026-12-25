package com.cms.fwedecode;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.util.*;
import java.util.concurrent.atomic.AtomicLong;

import com.cms.fwedecode.SignalNameResolver.VssUnits;

import static org.junit.jupiter.api.Assertions.*;

/**
 * {@link DdbSignalNameResolver#vssUnits}: the MANIFEST item's {@code vssUnits = "6.1"} marks a snapshot that
 * decodes VSS 6.1 units (spec 2026-12-07-vss-6-1-signal-alignment D11, T3.10 U2a). It comes back in the same
 * partition query as the names and is cached beside them. A failed or empty load, a base-name fallback and names
 * without a MANIFEST item answer UNKNOWN, never cached (review R1, R2); a bare-base sync ID is OLD (the pin).
 *
 * <p>Mutation log:
 * <pre>
 * VU1 (missing marker treated as new): queryByPk starts with vssUnits = true
 *   → no_marker_is_old, other_marker_value_is_old, empty_load_is_unknown_and_not_cached FAIL ✓ caught
 *     (and FWTelemetryProcessorVssUnitsTest, VssUnitsLakeTest)
 * VU2 (UNKNOWN answered OLD: R1/R2 gate returns VssUnits.OLD when the exact names aren't cached)
 *   → failed_read_is_unknown_and_not_cached, empty_load_is_unknown_and_not_cached, fallback_snapshot_is_unknown
 *     FAIL ✓ caught
 * VU3 (UNKNOWN cached: noManifest() also puts UNKNOWN in manifestVssUnits)
 *   → names_without_manifest_are_unknown_then_reread FAIL ✓ caught
 * VU4 (failed load cached: an UNKNOWN memo checked before resolve)
 *   → failed_read_is_unknown_and_not_cached, empty_load_is_unknown_and_not_cached FAIL ✓ caught
 * </pre>
 */
class DdbSignalNameResolverVssUnitsTest {

    private static final String TABLE = "cms-staging-decoder-manifest";
    private final AtomicLong now = new AtomicLong(1_000_000L);
    private DdbSignalNameResolverTest.FakeDecoderDdb fake;
    private DdbSignalNameResolver resolver;

    @BeforeEach
    void setUp() {
        fake = new DdbSignalNameResolverTest.FakeDecoderDdb();
        resolver = new DdbSignalNameResolver(fake, TABLE);
        resolver.clock = now::get;
    }

    private void addManifest(String pk, String vssUnits) {
        Map<String, AttributeValue> item = new HashMap<>();
        item.put("sk", AttributeValue.fromS("MANIFEST"));
        if (vssUnits != null) item.put("vssUnits", AttributeValue.fromS(vssUnits));
        fake.queryData.computeIfAbsent(pk, k -> new ArrayList<>()).add(item);
    }

    @Test
    void marker_is_new_and_costs_no_extra_read() {
        fake.addSignals("DECODER#m@new#1", Map.of(267, "Vehicle.Powertrain.TractionBattery.CurrentPower"));
        addManifest("DECODER#m@new#1", "6.1");
        assertEquals(1, resolver.resolve("m@new").size(), "the MANIFEST item is not a signal");
        assertEquals(VssUnits.NEW, resolver.vssUnits("m@new"));
        assertEquals(VssUnits.NEW, resolver.vssUnits("m@new"));
        assertEquals(List.of("DECODER#m@new#1"), fake.queriedPks, "one query for names and marker, then cached");
    }

    @Test
    void marker_without_prior_resolve_loads_the_snapshot() {
        fake.addSignals("DECODER#m@new#1", Map.of(1, "Vehicle.Speed"));
        addManifest("DECODER#m@new#1", "6.1");
        assertEquals(VssUnits.NEW, resolver.vssUnits("m@new"));
        assertEquals(1, fake.queriedPks.size());
    }

    @Test
    void no_marker_is_old() {
        fake.addSignals("DECODER#m@old#1", Map.of(1, "Vehicle.Speed"));
        addManifest("DECODER#m@old#1", null);
        assertEquals(VssUnits.OLD, resolver.vssUnits("m@old"));
    }

    @Test
    void names_without_manifest_are_unknown_then_reread() {
        // A snapshot read mid-write (names before the MANIFEST item): units unknown, re-read after the cooldown.
        fake.addSignals("DECODER#m@mid#1", Map.of(1, "Vehicle.Speed"));
        assertEquals(VssUnits.UNKNOWN, resolver.vssUnits("m@mid"));
        assertEquals(VssUnits.UNKNOWN, resolver.vssUnits("m@mid"));
        assertEquals(1, fake.queriedPks.size(), "no re-read inside the cooldown");
        addManifest("DECODER#m@mid#1", "6.1");
        now.addAndGet(DdbSignalNameResolver.EMPTY_RETRY_DELAY_MS);
        assertEquals(VssUnits.NEW, resolver.vssUnits("m@mid"), "the re-read finds the MANIFEST item");
        assertEquals(VssUnits.NEW, resolver.vssUnits("m@mid"));
        assertEquals(2, fake.queriedPks.size(), "then cached");
    }

    @Test
    void other_marker_value_is_old() {
        fake.addSignals("DECODER#m@x#1", Map.of(1, "Vehicle.Speed"));
        addManifest("DECODER#m@x#1", "6.0");
        assertEquals(VssUnits.OLD, resolver.vssUnits("m@x"));
    }

    @Test
    void marker_on_a_signal_item_is_ignored() {
        Map<String, AttributeValue> item = new HashMap<>();
        item.put("signalId", AttributeValue.fromN("1"));
        item.put("fullyQualifiedName", AttributeValue.fromS("Vehicle.Speed"));
        item.put("sk", AttributeValue.fromS("SIGNAL#1"));
        item.put("vssUnits", AttributeValue.fromS("6.1"));
        fake.queryData.put("DECODER#m@s#1", new ArrayList<>(List.of(item)));
        assertEquals(VssUnits.UNKNOWN, resolver.vssUnits("m@s"), "no MANIFEST item read");
        assertNotEquals(VssUnits.NEW, resolver.vssUnits("m@s"));
    }

    @Test
    void bare_base_sync_id_is_old_even_with_marker() {
        fake.addSignals("DECODER#m#1", Map.of(1, "Vehicle.Speed"));
        addManifest("DECODER#m#1", "6.1");
        assertEquals(VssUnits.OLD, resolver.vssUnits("m"));
        assertTrue(fake.queriedPks.isEmpty(), "no read for a bare-base sync ID");
    }

    @Test
    void fallback_snapshot_is_unknown() {
        // The exact snapshot is missing; the base partition serves the names, not this sync ID's MANIFEST (R2).
        fake.addSignals("DECODER#m#1", Map.of(1, "Vehicle.Speed"));
        addManifest("DECODER#m#1", null);
        assertEquals(1, resolver.resolve("m@missing").size());
        assertEquals(VssUnits.UNKNOWN, resolver.vssUnits("m@missing"));
        assertEquals(VssUnits.UNKNOWN, resolver.vssUnits("m@missing"), "inside the fallback recheck window too");
        assertEquals(VssUnits.OLD, resolver.vssUnits("m"), "the bare base itself stays old");
    }

    @Test
    void empty_load_is_unknown_and_not_cached() {
        assertEquals(VssUnits.UNKNOWN, resolver.vssUnits("m@late"));
        assertEquals(VssUnits.UNKNOWN, resolver.vssUnits("m@late"), "inside the cooldown");
        fake.addSignals("DECODER#m@late#1", Map.of(1, "Vehicle.Speed"));
        addManifest("DECODER#m@late#1", null);
        now.addAndGet(DdbSignalNameResolver.EMPTY_RETRY_DELAY_MS + 1);
        assertEquals(VssUnits.OLD, resolver.vssUnits("m@late"), "a later good load answers per the marker");
    }

    @Test
    void failed_read_is_unknown_and_not_cached() {
        DdbSignalNameResolverTest.FakeDecoderDdb flaky = new DdbSignalNameResolverTest.FakeDecoderDdb() {
            int calls = 0;
            @Override
            public QueryResponse query(QueryRequest req) {
                if (calls++ == 0) throw new RuntimeException("simulated throttle");
                return super.query(req);
            }
        };
        flaky.addSignals("DECODER#m@new#1", Map.of(1, "Vehicle.Speed"));
        Map<String, AttributeValue> manifest = new HashMap<>();
        manifest.put("sk", AttributeValue.fromS("MANIFEST"));
        manifest.put("vssUnits", AttributeValue.fromS("6.1"));
        flaky.queryData.get("DECODER#m@new#1").add(manifest);
        DdbSignalNameResolver r = new DdbSignalNameResolver(flaky, TABLE);
        r.clock = now::get;

        assertEquals(VssUnits.UNKNOWN, r.vssUnits("m@new"), "a failed read answers unknown");
        now.addAndGet(DdbSignalNameResolver.EMPTY_RETRY_DELAY_MS + 1);
        assertEquals(VssUnits.NEW, r.vssUnits("m@new"), "the failed answer was not cached; the retry reads the marker");
    }

    @Test
    void query_projects_the_marker() {
        fake.addSignals("DECODER#m@p#1", Map.of(1, "Vehicle.Speed"));
        List<QueryRequest> seen = new ArrayList<>();
        DdbSignalNameResolverTest.FakeDecoderDdb spy = new DdbSignalNameResolverTest.FakeDecoderDdb() {
            @Override
            public QueryResponse query(QueryRequest req) {
                seen.add(req);
                return fake.query(req);
            }
        };
        new DdbSignalNameResolver(spy, TABLE).resolve("m@p");
        QueryRequest q = seen.get(0);
        assertEquals("signalId, fullyQualifiedName, #sk, #vu", q.projectionExpression());
        assertEquals(Map.of("#sk", "sk", "#vu", "vssUnits"), q.expressionAttributeNames());
    }
}
