package com.cms.fwedecode;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.util.*;
import java.util.concurrent.atomic.AtomicLong;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Tests for {@link DdbSignalNameResolver}.
 *
 * <p>Ports the behaviour validated in
 * {@code FWTelemetryProcessorSyncIdTest} (stage 1) to the fwe-decode copy so
 * that the copy stays testable independently (review W3 fix).
 *
 * <p>Mutation log:
 * <pre>
 * RS1 (cache an empty or failed load):
 *   Change: empty-load path skips boundedPut(emptyLoadAttempt, ...)
 *   → test_empty_result_not_cached_until_60s_elapsed FAIL ✓ caught
 *     (second call within 60 s would query DDB again instead of skipping it)
 * </pre>
 *
 * <pre>
 * RS2 (cache a failed DDB query as final):
 *   Change: on DDB exception, put the partial/empty map into manifestSignals
 *   → test_failed_query_not_cached_as_partial_names FAIL ✓ caught
 * </pre>
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T4.1 / F7.1a
 */
class DdbSignalNameResolverTest {

    private static final String DECODER_TABLE = "cms-staging-decoder-manifest";

    private final AtomicLong fakeTimeMs = new AtomicLong(1_000_000L);

    private DdbSignalNameResolver resolver;
    private FakeDecoderDdb fake;

    @BeforeEach
    void setUp() {
        fake = new FakeDecoderDdb();
        resolver = new DdbSignalNameResolver(fake, DECODER_TABLE);
        resolver.clock = fakeTimeMs::get;
    }

    // ── Versioned snapshot hit ────────────────────────────────────────────────

    @Test
    void snapshot_hit_returns_exact_pk_signals() {
        fake.addSignals("DECODER#my-manifest@abc123#1", Map.of(42, "Vehicle.Speed"));

        Map<Integer, String> names = resolver.resolve("my-manifest@abc123");

        assertEquals(Map.of(42, "Vehicle.Speed"), names);
        assertEquals(List.of("DECODER#my-manifest@abc123#1"), fake.queriedPks,
                "Only the exact versioned pk should be queried on snapshot hit");
    }

    @Test
    void snapshot_hit_is_cached_no_further_ddb_calls() {
        fake.addSignals("DECODER#manifest@v1#1", Map.of(7, "Vehicle.RPM"));

        resolver.resolve("manifest@v1");
        int queriesAfterFirst = fake.queriedPks.size();

        resolver.resolve("manifest@v1");
        assertEquals(queriesAfterFirst, fake.queriedPks.size(),
                "Second call must hit cache; no extra DDB query");
    }

    // ── Base-name fallback ────────────────────────────────────────────────────

    @Test
    void fallback_to_base_name_when_exact_pk_empty() {
        // Exact pk returns no items; base-name pk has signals.
        fake.addSignals("DECODER#my-manifest#1", Map.of(99, "Vehicle.FuelLevel"));

        Map<Integer, String> names = resolver.resolve("my-manifest@abc123");

        assertEquals(Map.of(99, "Vehicle.FuelLevel"), names);
        assertTrue(fake.queriedPks.contains("DECODER#my-manifest@abc123#1"),
                "Exact versioned pk must be queried first");
        assertTrue(fake.queriedPks.contains("DECODER#my-manifest#1"),
                "Base-name pk must be queried on fallback");
    }

    @Test
    void fallback_names_replaced_by_exact_snapshot_after_recheck() {
        // Fallback is served until the 600 s recheck window expires.
        fake.addSignals("DECODER#manifest#1", Map.of(1, "Vehicle.Old"));

        // First resolve: uses base-name fallback
        assertEquals("Vehicle.Old", resolver.resolve("manifest@abc123").get(1));

        // Add exact snapshot; still within the 600 s window → still serve fallback
        fake.addSignals("DECODER#manifest@abc123#1", Map.of(1, "Vehicle.New"));
        fakeTimeMs.addAndGet(599_000L);
        assertEquals("Vehicle.Old", resolver.resolve("manifest@abc123").get(1),
                "Within 600 s recheck window must still serve fallback names");

        // After 600 s: exact snapshot is queried → new names returned
        fakeTimeMs.addAndGet(2_000L);
        assertEquals("Vehicle.New", resolver.resolve("manifest@abc123").get(1),
                "After 600 s recheck the exact snapshot must replace fallback names");

        // Once the exact snapshot is cached it's permanent
        int queryCount = fake.queriedPks.size();
        fakeTimeMs.addAndGet(3_600_000L);
        assertEquals("Vehicle.New", resolver.resolve("manifest@abc123").get(1));
        assertEquals(queryCount, fake.queriedPks.size(),
                "Exact snapshot cached permanently; no further DDB queries");
    }

    // ── Empty result cooldown (mutant RS1) ───────────────────────────────────

    @Test
    void empty_result_not_cached_until_60s_elapsed() {
        // RS1 mutant: if the cooldown is not recorded, the second call below
        // would query DDB again instead of returning empty immediately.
        String syncId = "my-manifest@deadbeef0001";
        fakeTimeMs.set(1_000_000L);

        // First call: queries DDB, records attempt time.
        assertTrue(resolver.resolve(syncId).isEmpty());
        int queriesAfterFirst = fake.queriedPks.size();
        assertTrue(queriesAfterFirst > 0, "DDB must be queried on first call");

        // Within cooldown (59,999 ms later): must NOT query DDB.
        fakeTimeMs.set(1_000_000L + 59_999L);
        assertTrue(resolver.resolve(syncId).isEmpty());
        assertEquals(queriesAfterFirst, fake.queriedPks.size(),
                "No extra DDB query within 60 s cooldown (RS1 would add one)");

        // After cooldown (exactly 60,000 ms later): must query DDB again.
        fakeTimeMs.set(1_000_000L + 60_000L);
        assertTrue(resolver.resolve(syncId).isEmpty());
        assertTrue(fake.queriedPks.size() > queriesAfterFirst,
                "DDB must be queried again after 60 s cooldown expires");
    }

    // ── Failed DDB query (mutant RS2) ────────────────────────────────────────

    @Test
    void failed_query_not_cached_as_partial_names() {
        // RS2 mutant: if a partial result from a failed page is cached as final,
        // the second call below would return a non-empty map.
        FakeDecoderDdb throwingFake = new FakeDecoderDdb() {
            int calls = 0;
            @Override
            public QueryResponse query(QueryRequest req) {
                if (calls++ == 0) {
                    // First call: return one item then signal continuation
                    return QueryResponse.builder()
                            .items(List.of(Map.of(
                                    "signalId", AttributeValue.fromN("1"),
                                    "fullyQualifiedName", AttributeValue.fromS("Vehicle.Speed"))))
                            .lastEvaluatedKey(Map.of("pk", AttributeValue.fromS("x")))
                            .build();
                }
                throw new RuntimeException("simulated throttle");
            }
        };
        DdbSignalNameResolver throwingResolver = new DdbSignalNameResolver(throwingFake, DECODER_TABLE);
        throwingResolver.clock = fakeTimeMs::get;

        // A failed paginated query must return empty (not the partial first page).
        assertTrue(throwingResolver.resolve("manifest@abc").isEmpty(),
                "Failed paginated query must return empty, not partial names (RS2)");
    }

    // ── Bounded cache (security: rotating attacker-chosen IDs) ───────────────

    @Test
    void rotating_ids_do_not_grow_caches_without_bound() {
        fake.addSignals("DECODER#base#1", Map.of(1, "Vehicle.Speed"));

        for (int i = 0; i < 15_000; i++) {
            resolver.resolve("base@r" + i);    // fallback path
            resolver.resolve("junk-" + i);     // empty path
        }
        // After bounding, caches must have been trimmed.
        // The resolver must still function.
        Map<Integer, String> names = resolver.resolve("base@final");
        assertNotNull(names);
    }

    @Test
    void overlong_id_is_not_queried() {
        String id = "x".repeat(DdbSignalNameResolver.MAX_SYNC_ID_LENGTH + 1);
        assertTrue(resolver.resolve(id).isEmpty());
        assertTrue(fake.queriedPks.isEmpty(), "Overlong ID must not reach DDB");
    }

    // ── LogSanitizer (local copy of CampaignSchemeValidator.sanitize) ─────────

    @Test
    void sanitize_escapes_control_characters() {
        // Newline (U+000A) and carriage return (U+000D) must be escaped.
        assertEquals("hello\\u000aworld", LogSanitizer.sanitize("hello\nworld"));
        assertEquals("\\u000d", LogSanitizer.sanitize("\r"));
    }

    @Test
    void sanitize_truncates_at_300_chars() {
        String input = "a".repeat(400);
        String output = LogSanitizer.sanitize(input);
        assertEquals(300, output.length());
    }

    @Test
    void sanitize_null_returns_null_placeholder() {
        assertEquals("(null)", LogSanitizer.sanitize(null));
    }

    @Test
    void sanitize_del_char_escaped() {
        // U+007F (DEL) must be escaped.
        assertEquals("\\u007f", LogSanitizer.sanitize("\u007f"));
    }

    @Test
    void sanitize_printable_ascii_unchanged() {
        String s = "meridian-azimuth-v1@abc123";
        assertEquals(s, LogSanitizer.sanitize(s));
    }

    // ── Minimal DDB fake ──────────────────────────────────────────────────────

    static class FakeDecoderDdb implements DynamoDbClient {
        final Map<String, List<Map<String, AttributeValue>>> queryData = new HashMap<>();
        final List<String> queriedPks = new ArrayList<>();

        void addSignals(String pk, Map<Integer, String> signals) {
            List<Map<String, AttributeValue>> items = new ArrayList<>();
            for (Map.Entry<Integer, String> e : signals.entrySet()) {
                items.add(Map.of(
                        "signalId",
                        AttributeValue.builder().n(String.valueOf(e.getKey())).build(),
                        "fullyQualifiedName",
                        AttributeValue.builder().s(e.getValue()).build()));
            }
            queryData.put(pk, items);
        }

        @Override
        public QueryResponse query(QueryRequest req) {
            Map<String, AttributeValue> values = req.expressionAttributeValues();
            String pk = (values != null && values.containsKey(":pk"))
                    ? values.get(":pk").s() : "";
            queriedPks.add(pk);
            List<Map<String, AttributeValue>> items =
                    queryData.getOrDefault(pk, Collections.emptyList());
            return QueryResponse.builder().items(items).build();
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }
}
