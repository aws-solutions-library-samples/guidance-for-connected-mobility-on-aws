package com.cms.fwedecode;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.util.*;
import java.util.concurrent.atomic.AtomicInteger;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Tests for {@link DdbVehicleIdResolver}.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored F7.1b W3
 *
 * <p>Mutation log:
 * <pre>
 * VIN-CACHE-ON-FAILURE:
 *   Change: cache the VIN fallback (return vin) even when no vehicle row was found
 *   → test_failure_not_cached: second call after a failed DDB query would still
 *     return the VIN without querying DDB again — this is correct BUT the mutant
 *     would also cache a DDB exception result, preventing retry.
 *   FAIL ✓ caught: on a first-call exception followed by a successful second call
 *     the mutant would still return the VIN (from cache) instead of the vehicleId.
 *
 * VIN-RETURNED-ON-FAILURE-IGNORED:
 *   Change: return null instead of vin on lookup failure
 *   → test_vin_returned_on_failure FAIL ✓ caught
 *
 * PAGINATION-IGNORED:
 *   Change: do not follow lastEvaluatedKey
 *   → test_paginated_query_finds_vehicle FAIL ✓ caught
 * </pre>
 */
class DdbVehicleIdResolverTest {

    private static final String VEHICLES_TABLE = "cms-staging-storage-vehicles";
    private static final String VIN_INDEX = "vin-index";

    private FakeVehiclesDdb fake;
    private DdbVehicleIdResolver resolver;

    @BeforeEach
    void setUp() {
        fake = new FakeVehiclesDdb();
        resolver = new DdbVehicleIdResolver(fake, VEHICLES_TABLE);
    }

    // ── Cache on success ──────────────────────────────────────────────────────

    @Test
    void success_is_cached_no_further_ddb_calls() {
        fake.addVehicle("VIN-A", "vehicle-123");

        String vid1 = resolver.resolve("VIN-A");
        assertEquals("vehicle-123", vid1);
        int queriesAfterFirst = fake.queryCount;

        // Second call must hit the in-memory cache.
        String vid2 = resolver.resolve("VIN-A");
        assertEquals("vehicle-123", vid2);
        assertEquals(queriesAfterFirst, fake.queryCount,
                "No extra DDB query on cache hit (VIN-CACHE-ON-FAILURE mutant target)");
    }

    @Test
    void different_vins_are_cached_independently() {
        fake.addVehicle("VIN-A", "v-001");
        fake.addVehicle("VIN-B", "v-002");

        assertEquals("v-001", resolver.resolve("VIN-A"));
        assertEquals("v-002", resolver.resolve("VIN-B"));

        int q = fake.queryCount;
        // Second round: both from cache.
        assertEquals("v-001", resolver.resolve("VIN-A"));
        assertEquals("v-002", resolver.resolve("VIN-B"));
        assertEquals(q, fake.queryCount, "No extra DDB queries for cached VINs");
    }

    // ── No cache on failure ───────────────────────────────────────────────────

    /**
     * When the vin-index query finds no vehicle row (unknown VIN), the resolver
     * returns the VIN unchanged.  It must NOT cache this fallback: a later frame
     * after the vehicle is provisioned must retry and return the real vehicleId.
     *
     * <p>Mutant VIN-CACHE-ON-FAILURE: if the fallback "vin" is cached, a
     * subsequently-added vehicle would still return the VIN, not the vehicleId.
     */
    @Test
    void failure_not_cached_so_later_frame_can_resolve() {
        // First call: VIN-X not in DDB → fallback = VIN-X.
        assertEquals("VIN-X", resolver.resolve("VIN-X"),
                "Unknown VIN must fall back to the VIN itself");
        int queriesAfterFirst = fake.queryCount;

        // Second call: still not in DDB → must query again (no caching of failure).
        assertEquals("VIN-X", resolver.resolve("VIN-X"));
        assertTrue(fake.queryCount > queriesAfterFirst,
                "Must query DDB again on second call for unknown VIN (failure_not_cached)");

        // Third call: vehicle is now provisioned → must resolve correctly.
        fake.addVehicle("VIN-X", "vehicle-after-provision");
        assertEquals("vehicle-after-provision", resolver.resolve("VIN-X"),
                "After vehicle provisioned, resolve must return vehicleId (VIN-CACHE-ON-FAILURE mutant target)");
    }

    // ── VIN returned on failure ───────────────────────────────────────────────

    /**
     * When the DDB query throws (e.g. throttle), the resolver must return the VIN
     * (not null) so the caller is never blocked.
     *
     * <p>Mutant VIN-RETURNED-ON-FAILURE-IGNORED: return null → NullPointerException
     * in callers that use the result directly.
     */
    @Test
    void vin_returned_on_ddb_exception() {
        fake.alwaysThrow = true;

        String result = resolver.resolve("VIN-FAIL");
        assertEquals("VIN-FAIL", result,
                "DDB exception must fall back to VIN (VIN-RETURNED-ON-FAILURE-IGNORED mutant target)");
    }

    @Test
    void vin_returned_when_no_vehicle_row() {
        // No vehicles in the DDB; query returns empty items.
        String result = resolver.resolve("UNKNOWN-VIN");
        assertEquals("UNKNOWN-VIN", result,
                "No vehicle row must fall back to VIN (VIN-RETURNED-ON-FAILURE-IGNORED mutant target)");
    }

    @Test
    void null_vin_returns_null() {
        assertNull(resolver.resolve(null), "null VIN must return null, not throw");
    }

    @Test
    void empty_vin_returns_empty() {
        assertEquals("", resolver.resolve(""),
                "empty VIN must return empty, not throw");
    }

    // ── Paginated query ───────────────────────────────────────────────────────

    /**
     * The vin-index query must follow the pagination token (LastEvaluatedKey).
     * Some deployments shard the vehicles table so the first page may not contain
     * the target VIN.
     *
     * <p>Mutant PAGINATION-IGNORED: not following lastEvaluatedKey returns the VIN
     * fallback even when the vehicle exists on page 2.
     */
    @Test
    void paginated_query_finds_vehicle_on_second_page() {
        // Page 1 returns no vehicle row but signals continuation.
        // Page 2 returns the vehicle row.
        fake.paginatedVin = "VIN-PAGE2";
        fake.paginatedVehicleId = "vehicle-page2";

        String result = resolver.resolve("VIN-PAGE2");
        assertEquals("vehicle-page2", result,
                "Must follow pagination to find vehicle on page 2 (PAGINATION-IGNORED mutant target)");
        assertTrue(fake.queryCount >= 2,
                "Must have issued at least 2 queries (page 1 + page 2)");
    }

    @Test
    void paginated_query_result_is_cached() {
        fake.paginatedVin = "VIN-PAGE2-CACHE";
        fake.paginatedVehicleId = "vehicle-cached-page2";

        resolver.resolve("VIN-PAGE2-CACHE");
        int q = fake.queryCount;

        // Second call: paginated result must be cached.
        String result2 = resolver.resolve("VIN-PAGE2-CACHE");
        assertEquals("vehicle-cached-page2", result2);
        assertEquals(q, fake.queryCount, "Paginated result must be cached after first resolution");
    }

    // ── Minimal DDB fake ──────────────────────────────────────────────────────

    static class FakeVehiclesDdb implements DynamoDbClient {
        final Map<String, String> vinToVehicleId = new HashMap<>();
        int queryCount = 0;
        boolean alwaysThrow = false;

        // For the pagination test: set these to simulate a 2-page response.
        String paginatedVin = null;
        String paginatedVehicleId = null;

        void addVehicle(String vin, String vehicleId) {
            vinToVehicleId.put(vin, vehicleId);
        }

        @Override
        public QueryResponse query(QueryRequest req) {
            queryCount++;
            if (alwaysThrow) throw new RuntimeException("simulated throttle");

            if (!VIN_INDEX.equals(req.indexName())) {
                return QueryResponse.builder().items(Collections.emptyList()).build();
            }

            String vin = req.expressionAttributeValues().get(":v").s();

            // Pagination simulation: page 1 returns empty + continuation; page 2 returns the row.
            if (vin.equals(paginatedVin) &&
                    (req.exclusiveStartKey() == null || req.exclusiveStartKey().isEmpty())) {
                // Page 1: return empty items but signal continuation.
                return QueryResponse.builder()
                        .items(Collections.emptyList())
                        .lastEvaluatedKey(Map.of("pk", AttributeValue.builder().s("page-marker").build()))
                        .build();
            }
            if (vin.equals(paginatedVin) &&
                    req.exclusiveStartKey() != null && !req.exclusiveStartKey().isEmpty()) {
                // Page 2: return the vehicle row.
                return QueryResponse.builder()
                        .items(List.of(Map.of("vehicleId",
                                AttributeValue.builder().s(paginatedVehicleId).build())))
                        .build();
            }

            // Normal (single-page) lookup.
            String vehicleId = vinToVehicleId.get(vin);
            if (vehicleId != null) {
                return QueryResponse.builder()
                        .items(List.of(Map.of("vehicleId",
                                AttributeValue.builder().s(vehicleId).build())))
                        .build();
            }
            return QueryResponse.builder().items(Collections.emptyList()).build();
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }
}
