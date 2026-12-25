package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.apache.logging.log4j.Level;
import org.apache.logging.log4j.LogManager;
import org.apache.logging.log4j.core.LogEvent;
import org.apache.logging.log4j.core.Logger;
import org.apache.logging.log4j.core.appender.AbstractAppender;
import org.apache.logging.log4j.core.config.Property;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.io.InputStream;
import java.util.*;
import java.util.concurrent.atomic.AtomicInteger;

import static org.junit.Assert.*;

/**
 * Red-phase tests for {@link PerCarManifestResolver} driven by
 * {@code manifest_resolution_vectors.json}.
 *
 * <p>All resolution-vector tests FAIL on assertion against the stub (which always
 * returns skip=false with all null fields). Caching tests FAIL because the stub
 * never touches the Store.
 */
public class PerCarManifestResolverTest {

    private static final ObjectMapper MAPPER = new ObjectMapper();

    // ─────────────────────────────────────────────────────────────────────────
    // Log capture (log4j2)
    // ─────────────────────────────────────────────────────────────────────────

    static class ListAppender extends AbstractAppender {
        final List<LogEvent> events = new ArrayList<>();
        ListAppender() {
            super("test-capture", null, null, false, Property.EMPTY_ARRAY);
            start();
        }
        @Override public void append(LogEvent event) { events.add(event.toImmutable()); }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Store helpers
    // ─────────────────────────────────────────────────────────────────────────

    /** Builds minimal DecoderManifest bytes that parse to the given syncId with one CAN signal. */
    static byte[] manifestBytes(String syncId) {
        return DecoderManifest.newBuilder()
                .setSyncId(syncId)
                .addCanSignals(CANSignal.newBuilder().setSignalId(1).build())
                .build().toByteArray();
    }

    /** Converts a JSON object node to a DynamoDB attribute map (string values only). */
    static Map<String, AttributeValue> jsonToAvMap(JsonNode node) {
        if (node == null || node.isNull()) return null;
        Map<String, AttributeValue> m = new LinkedHashMap<>();
        node.fields().forEachRemaining(e -> {
            JsonNode v = e.getValue();
            if (v.isTextual()) m.put(e.getKey(), AttributeValue.fromS(v.asText()));
            else if (v.isNumber()) m.put(e.getKey(), AttributeValue.fromN(v.asText()));
            else if (v.isBoolean()) m.put(e.getKey(), AttributeValue.fromBool(v.asBoolean()));
        });
        return m;
    }

    /** Builds a Store from a single resolution vector JSON node. */
    static PerCarManifestResolver.Store storeFromVector(JsonNode vec) {
        // vehicles
        Map<String, Map<String, AttributeValue>> vehicles = new HashMap<>();
        JsonNode vNode = vec.get("vehicle");
        if (vNode != null && !vNode.isNull()) {
            Map<String, AttributeValue> vItem = jsonToAvMap(vNode);
            String vin = vNode.has("vehicleId") ? vNode.get("vehicleId").asText() : null;
            if (vin != null) vehicles.put(vin, vItem);
        }

        // models
        List<Map<String, AttributeValue>> models = new ArrayList<>();
        for (JsonNode mNode : vec.get("models")) {
            models.add(jsonToAvMap(mNode));
        }

        // pointers: JSON keyed by baseName → {syncId, s3Key?}
        Map<String, Map<String, AttributeValue>> pointers = new HashMap<>();
        vec.get("pointers").fields().forEachRemaining(e -> {
            pointers.put(e.getKey(), jsonToAvMap(e.getValue()));
        });

        // objects: JSON keyed by s3Key → syncId string (we build bytes that parse to that syncId)
        Map<String, byte[]> objectMap = new HashMap<>();
        vec.get("objects").fields().forEachRemaining(e -> {
            objectMap.put(e.getKey(), manifestBytes(e.getValue().asText()));
        });

        return new PerCarManifestResolver.Store() {
            @Override public Map<String, AttributeValue> vehicle(String vin) {
                return vehicles.get(vin);
            }
            @Override public List<Map<String, AttributeValue>> modelRows() { return models; }
            @Override public Map<String, AttributeValue> pointer(String baseName) {
                return pointers.get(baseName);
            }
            @Override public byte[] object(String s3Key) { return objectMap.get(s3Key); }
        };
    }

    /** Looks up a vector by name; fails the test if not found. */
    static JsonNode vectorByName(JsonNode vectors, String name) {
        for (JsonNode v : vectors) {
            if (name.equals(v.get("name").asText())) return v;
        }
        throw new AssertionError("no vector named: " + name);
    }

    private static JsonNode loadVectors() throws Exception {
        InputStream is = PerCarManifestResolverTest.class.getResourceAsStream(
                "/manifest_resolution_vectors.json");
        assertNotNull("manifest_resolution_vectors.json must be on the test classpath", is);
        return MAPPER.readTree(is);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 1. Resolution vectors — one assertion per vector in a named loop
    //    All FAIL against the stub.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void allResolutionVectors_matchExpectedOutcome() throws Exception {
        JsonNode root = loadVectors();
        JsonNode vectors = root.get("vectors");

        int ran = 0;
        List<String> failures = new ArrayList<>();

        for (JsonNode vec : vectors) {
            String name = vec.get("name").asText();
            String vin  = vec.get("vin").asText();
            JsonNode exp = vec.get("expect");
            String expectedOutcome = exp.get("outcome").asText();

            PerCarManifestResolver.Store store = storeFromVector(vec);
            long[] tick = {0L};
            PerCarManifestResolver resolver = new PerCarManifestResolver(store, () -> tick[0]);

            PerCarManifestResolver.Resolution r = resolver.resolve(vin);

            try {
                boolean expectSkip = "SKIP".equals(expectedOutcome);
                assertEquals("skip mismatch for vector [" + name + "]", expectSkip, r.skip);

                // D3: a SKIP before the model resolves carries baseName JSON null (asText() would give "null").
                JsonNode baseNode = exp.get("baseName");
                String expectedBase = (baseNode == null || baseNode.isNull()) ? null : baseNode.asText();
                assertEquals("baseName mismatch for vector [" + name + "]", expectedBase, r.baseName);

                if (expectSkip) {
                    assertNull("manifest must be null for SKIP [" + name + "]", r.manifest);
                    String expSkipReason = exp.get("skipReason").asText();
                    assertEquals("skipReason mismatch for vector [" + name + "]",
                            expSkipReason, r.skipReason);
                } else {
                    // RESOLVED
                    assertNotNull("manifest must be non-null for RESOLVED [" + name + "]", r.manifest);
                    String expSyncId = exp.get("syncId").asText();
                    assertEquals("manifest.syncId mismatch for vector [" + name + "]",
                            expSyncId, r.manifest.syncId);
                    String expS3Key = exp.get("s3Key").asText();
                    assertEquals("s3Key mismatch for vector [" + name + "]", expS3Key, r.s3Key);
                    assertNull("skipReason must be null for RESOLVED [" + name + "]", r.skipReason);
                }
            } catch (AssertionError ae) {
                failures.add("[" + name + "]: " + ae.getMessage());
            }
            ran++;
        }

        // Fail with a summary of all vector failures (expected: all fail against stub)
        if (!failures.isEmpty()) {
            fail(failures.size() + " vector(s) failed:\n" + String.join("\n", failures));
        }
        assertEquals("all vectors must have run", vectors.size(), ran);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 2. Exact vector count
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void allVectorsRan_count() throws Exception {
        JsonNode root = loadVectors();
        int count = root.get("vectors").size();
        assertEquals("resolution vector file must have exactly 17 vectors", 17, count);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 3. SKIP logs DecoderManifestFetchFailed with vehicle= and reason=
    //    FAILS against stub (stub logs nothing)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void skipLogs_decoderManifestFetchFailed() throws Exception {
        JsonNode root = loadVectors();
        JsonNode vec = vectorByName(root.get("vectors"),
                "published pointer, object missing: SKIP, not baseline");
        String vin = vec.get("vin").asText();
        String expectedSkipReason = vec.get("expect").get("skipReason").asText();

        PerCarManifestResolver.Store store = storeFromVector(vec);
        long[] tick = {0L};
        PerCarManifestResolver resolver = new PerCarManifestResolver(store, () -> tick[0]);

        Logger logger = (Logger) LogManager.getLogger(PerCarManifestResolver.class);
        ListAppender appender = new ListAppender();
        logger.addAppender(appender);
        // C1: do NOT lower the logger to DEBUG; production level is INFO and LOG.error must be visible at INFO.
        try {
            resolver.resolve(vin);
            boolean found = appender.events.stream().anyMatch(e -> {
                String msg = e.getMessage().getFormattedMessage();
                return e.getLevel() == Level.ERROR    // C1 mutant: LOG.error → LOG.debug makes this false
                        && msg.contains("DecoderManifestFetchFailed")
                        && msg.contains("vehicle=" + vin)
                        && msg.contains("reason=" + expectedSkipReason);
            });
            assertTrue("SKIP must log DecoderManifestFetchFailed at ERROR with vehicle= and reason=; "
                    + "log count=" + appender.events.size(), found);
        } finally {
            logger.removeAppender(appender);
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 11. W1: a read exception from pointer() is caught, returns SKIP (not cached),
    //     logged at ERROR. The next call retries and resolves.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void readError_skipNotCached() throws Exception {
        JsonNode root = loadVectors();
        JsonNode vec = vectorByName(root.get("vectors"), "azimuth published");
        String vin = vec.get("vin").asText();

        AtomicInteger pointerCalls = new AtomicInteger();
        PerCarManifestResolver.Store base = storeFromVector(vec);
        PerCarManifestResolver.Store throwingStore = new PerCarManifestResolver.Store() {
            @Override public Map<String, AttributeValue> vehicle(String v) { return base.vehicle(v); }
            @Override public List<Map<String, AttributeValue>> modelRows()  { return base.modelRows(); }
            @Override public Map<String, AttributeValue> pointer(String b) {
                // W1 mutant target: throw on first call only
                if (pointerCalls.getAndIncrement() == 0) throw new RuntimeException("simulated throttle");
                return base.pointer(b);
            }
            @Override public byte[] object(String k) { return base.object(k); }
        };

        long[] tick = {0L};
        PerCarManifestResolver resolver = new PerCarManifestResolver(throwingStore, () -> tick[0]);

        Logger logger = (Logger) LogManager.getLogger(PerCarManifestResolver.class);
        ListAppender appender = new ListAppender();
        logger.addAppender(appender);
        try {
            // First call: pointer() throws → SKIP, not cached
            PerCarManifestResolver.Resolution r1 = resolver.resolve(vin);
            assertTrue("first call must be SKIP on read error", r1.skip);
            assertEquals("skipReason must name the exception class",
                    "read failed: RuntimeException", r1.skipReason);

            boolean loggedAtError = appender.events.stream().anyMatch(e ->
                    e.getLevel() == Level.ERROR
                    && e.getMessage().getFormattedMessage().contains("DecoderManifestFetchFailed")
                    && e.getMessage().getFormattedMessage().contains("vehicle=" + vin));
            assertTrue("read error must be logged at ERROR with DecoderManifestFetchFailed", loggedAtError);

            // Second call: pointer was never cached (exception happened before the put),
            // so it is retried; this time it succeeds → RESOLVED.
            PerCarManifestResolver.Resolution r2 = resolver.resolve(vin);
            assertFalse("second call must RESOLVE after the exception clears", r2.skip);
            assertNotNull("manifest must be non-null for second call", r2.manifest);
        } finally {
            logger.removeAppender(appender);
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 4. Caching: vehicle read once within 10-minute window
    //    FAILS against stub (vehicle() called 0 times, not 1)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void vehicleCached_withinTenMinuteWindow() throws Exception {
        JsonNode root = loadVectors();
        JsonNode vec = vectorByName(root.get("vectors"), "azimuth published");
        String vin  = vec.get("vin").asText();

        AtomicInteger vehicleCalls = new AtomicInteger();
        long[] tick = {0L};

        PerCarManifestResolver.Store counting = new PerCarManifestResolver.Store() {
            final PerCarManifestResolver.Store delegate = storeFromVector(vec);
            @Override public Map<String, AttributeValue> vehicle(String v) {
                vehicleCalls.incrementAndGet();
                return delegate.vehicle(v);
            }
            @Override public List<Map<String, AttributeValue>> modelRows() { return delegate.modelRows(); }
            @Override public Map<String, AttributeValue> pointer(String b) { return delegate.pointer(b); }
            @Override public byte[] object(String k) { return delegate.object(k); }
        };

        PerCarManifestResolver resolver = new PerCarManifestResolver(counting, () -> tick[0]);

        // Two resolves within the 10-minute window
        resolver.resolve(vin);
        tick[0] = 9 * 60 * 1000L; // 9 minutes — still within window
        resolver.resolve(vin);

        assertEquals("vehicle() must be called exactly once within the cache window", 1, vehicleCalls.get());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 5. Caching: vehicle re-read after 10-minute window expires
    //    FAILS against stub (vehicle() called 0 times, not 2)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void vehicleRefreshed_afterTenMinuteWindow() throws Exception {
        JsonNode root = loadVectors();
        JsonNode vec = vectorByName(root.get("vectors"), "azimuth published");
        String vin  = vec.get("vin").asText();

        AtomicInteger vehicleCalls = new AtomicInteger();
        long[] tick = {0L};

        PerCarManifestResolver.Store counting = new PerCarManifestResolver.Store() {
            final PerCarManifestResolver.Store delegate = storeFromVector(vec);
            @Override public Map<String, AttributeValue> vehicle(String v) {
                vehicleCalls.incrementAndGet();
                return delegate.vehicle(v);
            }
            @Override public List<Map<String, AttributeValue>> modelRows() { return delegate.modelRows(); }
            @Override public Map<String, AttributeValue> pointer(String b) { return delegate.pointer(b); }
            @Override public byte[] object(String k) { return delegate.object(k); }
        };

        PerCarManifestResolver resolver = new PerCarManifestResolver(counting, () -> tick[0]);

        resolver.resolve(vin);
        tick[0] = 10 * 60 * 1000L + 1; // just past the 10-minute window
        resolver.resolve(vin);

        assertEquals("vehicle() must be re-read after cache window expires", 2, vehicleCalls.get());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 6. Caching: modelRows() read once per 10-minute window (shared across cars)
    //    FAILS against stub (modelRows() called 0 times after first resolve)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void modelRows_cachedWithinTenMinuteWindow() throws Exception {
        JsonNode root = loadVectors();
        // Two VINs that both resolve to meridian-azimuth-v1 (share the same model Scan)
        JsonNode vec0 = vectorByName(root.get("vectors"), "azimuth published");
        JsonNode vec7 = vectorByName(root.get("vectors"),
                "highest ACTIVE version wins by integer compare (10 beats 2; INACTIVE 11 ignored)");
        String vin1 = vec0.get("vin").asText();
        String vin2 = vec7.get("vin").asText();

        AtomicInteger modelRowCalls = new AtomicInteger();
        long[] tick = {0L};

        // Combined vehicle map; both cars share the azimuth model/pointer from vec0
        Map<String, Map<String, AttributeValue>> vehicles = new HashMap<>();
        vehicles.put(vin1, jsonToAvMap(vec0.get("vehicle")));
        vehicles.put(vin2, jsonToAvMap(vec7.get("vehicle")));
        PerCarManifestResolver.Store base = storeFromVector(vec0);

        PerCarManifestResolver.Store counting = new PerCarManifestResolver.Store() {
            @Override public Map<String, AttributeValue> vehicle(String v) { return vehicles.get(v); }
            @Override public List<Map<String, AttributeValue>> modelRows() {
                modelRowCalls.incrementAndGet();
                return base.modelRows();
            }
            @Override public Map<String, AttributeValue> pointer(String b) { return base.pointer(b); }
            @Override public byte[] object(String k) { return base.object(k); }
        };

        PerCarManifestResolver resolver = new PerCarManifestResolver(counting, () -> tick[0]);

        // First car at t=0 → one Scan
        resolver.resolve(vin1);
        assertEquals("modelRows() must be called once after first resolve", 1, modelRowCalls.get());

        // Second car within window → no additional Scan
        resolver.resolve(vin2);
        assertEquals("modelRows() must still be 1 within the 10-min window", 1, modelRowCalls.get());

        // After 10 min → Scan again
        tick[0] = 10 * 60 * 1000L + 1;
        resolver.resolve(vin1);
        assertEquals("modelRows() must be re-read after 10-min window", 2, modelRowCalls.get());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 7. Caching: pointer NOT re-read before 30 s; re-read at 31 s
    //    FAILS against stub (pointer() called 0 times after first resolve)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void pointerCache_notReReadBefore30s_reReadAfter() throws Exception {
        JsonNode root = loadVectors();
        JsonNode vec = vectorByName(root.get("vectors"), "azimuth published");
        String vin  = vec.get("vin").asText();

        AtomicInteger pointerCalls = new AtomicInteger();
        long[] tick = {0L};

        PerCarManifestResolver.Store counting = new PerCarManifestResolver.Store() {
            final PerCarManifestResolver.Store delegate = storeFromVector(vec);
            @Override public Map<String, AttributeValue> vehicle(String v) { return delegate.vehicle(v); }
            @Override public List<Map<String, AttributeValue>> modelRows() { return delegate.modelRows(); }
            @Override public Map<String, AttributeValue> pointer(String b) {
                pointerCalls.incrementAndGet();
                return delegate.pointer(b);
            }
            @Override public byte[] object(String k) { return delegate.object(k); }
        };

        PerCarManifestResolver resolver = new PerCarManifestResolver(counting, () -> tick[0]);

        // First resolve — pointer(s) fetched
        resolver.resolve(vin);
        int callsAfterFirst = pointerCalls.get();
        assertTrue("pointer() must be called at least once on first resolve; got " + callsAfterFirst,
                callsAfterFirst >= 1);

        // t+29 s: still within 30-s cache — pointer NOT re-read
        tick[0] = 29 * 1000L;
        resolver.resolve(vin);
        assertEquals("pointer() must NOT be re-read before 30 s; got " + pointerCalls.get(),
                callsAfterFirst, pointerCalls.get());

        // t+31 s: past cache — pointer re-read
        tick[0] = 31 * 1000L;
        resolver.resolve(vin);
        assertTrue("pointer() must be re-read after 30 s; got " + pointerCalls.get(),
                pointerCalls.get() > callsAfterFirst);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 8. Caching: object() called once per sync ID, even across a pointer refresh
    //    that returns the same sync ID
    //    FAILS against stub (object() called 0 times)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void objectCached_sameSyncId_acrossPointerRefresh() throws Exception {
        JsonNode root = loadVectors();
        JsonNode vec = vectorByName(root.get("vectors"), "azimuth published");
        String vin  = vec.get("vin").asText();

        AtomicInteger objectCalls = new AtomicInteger();
        long[] tick = {0L};

        PerCarManifestResolver.Store counting = new PerCarManifestResolver.Store() {
            final PerCarManifestResolver.Store delegate = storeFromVector(vec);
            @Override public Map<String, AttributeValue> vehicle(String v) { return delegate.vehicle(v); }
            @Override public List<Map<String, AttributeValue>> modelRows() { return delegate.modelRows(); }
            @Override public Map<String, AttributeValue> pointer(String b) { return delegate.pointer(b); }
            @Override public byte[] object(String k) {
                objectCalls.incrementAndGet();
                return delegate.object(k);
            }
        };

        PerCarManifestResolver resolver = new PerCarManifestResolver(counting, () -> tick[0]);

        // t=0: resolve — object fetched for the azimuth syncId
        resolver.resolve(vin);
        assertEquals("object() must be called once on first resolve", 1, objectCalls.get());

        // t=31 s: pointer re-fetched (same syncId); object must NOT be re-fetched
        tick[0] = 31 * 1000L;
        resolver.resolve(vin);
        assertEquals("object() must stay at 1: same syncId is cached forever", 1, objectCalls.get());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 9. Caching: object() re-fetched once when pointer moves to a new sync ID
    //    FAILS against stub (object() called 0 times)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void objectReRead_onPointerMoveToDifferentSyncId() throws Exception {
        JsonNode root = loadVectors();
        JsonNode vec = vectorByName(root.get("vectors"), "azimuth published");
        String vin      = vec.get("vin").asText();
        JsonNode ptrNode = vec.get("pointers").get("meridian-azimuth-v1");
        String origSyncId = ptrNode.get("syncId").asText();
        String origS3Key  = ptrNode.get("s3Key").asText();

        // New pointer for the second poll (different sync ID)
        String newSyncId = "meridian-azimuth-v1@newSyncIdForTest";
        String newS3Key  = "fwe-manifests/meridian-azimuth-v1/newkey.bin";

        Map<String, AttributeValue> origPtr = new LinkedHashMap<>();
        origPtr.put("syncId", AttributeValue.fromS(origSyncId));
        origPtr.put("s3Key",  AttributeValue.fromS(origS3Key));

        Map<String, AttributeValue> newPtr = new LinkedHashMap<>();
        newPtr.put("syncId", AttributeValue.fromS(newSyncId));
        newPtr.put("s3Key",  AttributeValue.fromS(newS3Key));

        Map<String, byte[]> extra = new HashMap<>();
        extra.put(newS3Key, manifestBytes(newSyncId));

        AtomicInteger objectCalls = new AtomicInteger();
        long[] tick = {0L};

        PerCarManifestResolver.Store base = storeFromVector(vec);
        PerCarManifestResolver.Store store = new PerCarManifestResolver.Store() {
            @Override public Map<String, AttributeValue> vehicle(String v) { return base.vehicle(v); }
            @Override public List<Map<String, AttributeValue>> modelRows() { return base.modelRows(); }
            @Override public Map<String, AttributeValue> pointer(String b) {
                if ("meridian-azimuth-v1".equals(b) && tick[0] >= 31_000L) return newPtr;
                return base.pointer(b);
            }
            @Override public byte[] object(String k) {
                objectCalls.incrementAndGet();
                byte[] bytes = extra.get(k);
                return bytes != null ? bytes : base.object(k);
            }
        };

        PerCarManifestResolver resolver = new PerCarManifestResolver(store, () -> tick[0]);

        // t=0: resolve — object fetched for origSyncId
        resolver.resolve(vin);
        assertEquals("object() must be called once on first resolve", 1, objectCalls.get());

        // t=31 s: pointer moves to newSyncId; object must be fetched once more
        tick[0] = 31_000L;
        resolver.resolve(vin);
        assertEquals("object() must be re-fetched on pointer move to new syncId", 2, objectCalls.get());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 10. Caching: object() called once for two cars pointing to the same pointer
    //     FAILS against stub (object() called 0 times, not 1)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void objectShared_acrossTwoCarsOnSamePointer() throws Exception {
        JsonNode root = loadVectors();

        // Both VINs resolve through meridian-azimuth-v1 to the same sync ID
        JsonNode vec0 = vectorByName(root.get("vectors"), "azimuth published");
        JsonNode vec7 = vectorByName(root.get("vectors"),
                "highest ACTIVE version wins by integer compare (10 beats 2; INACTIVE 11 ignored)");

        AtomicInteger objectCalls = new AtomicInteger();

        Map<String, Map<String, AttributeValue>> vehicles = new HashMap<>();
        for (JsonNode v : Arrays.asList(vec0, vec7)) {
            JsonNode vn = v.get("vehicle");
            if (vn != null && !vn.isNull() && vn.has("vehicleId")) {
                vehicles.put(vn.get("vehicleId").asText(), jsonToAvMap(vn));
            }
        }
        PerCarManifestResolver.Store base = storeFromVector(vec0);

        PerCarManifestResolver.Store counting = new PerCarManifestResolver.Store() {
            @Override public Map<String, AttributeValue> vehicle(String vin) { return vehicles.get(vin); }
            @Override public List<Map<String, AttributeValue>> modelRows() { return base.modelRows(); }
            @Override public Map<String, AttributeValue> pointer(String b) { return base.pointer(b); }
            @Override public byte[] object(String k) {
                objectCalls.incrementAndGet();
                return base.object(k);
            }
        };

        PerCarManifestResolver resolver = new PerCarManifestResolver(counting, () -> 0L);

        resolver.resolve(vec0.get("vin").asText());
        resolver.resolve(vec7.get("vin").asText());

        assertEquals("object() must be called exactly once when two cars share the same pointer",
                1, objectCalls.get());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Retire spec 2026-12-07-retire-cms-fleet-model D3: a model row WITHOUT
    // decoderManifestRef (absent, not blank) is SKIP "model has no
    // decoderManifestRef" with baseName null. No baseline fallback.
    //
    // Mutant (reverse-apply 419ad619e): absent ref → use modelManifestName as
    // targetBase. With the mutant baseName is "MERIDIAN-AZIMUTH" and the
    // skipReason names that pointer, so both assertions below fail.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void absentDecoderManifestRef_skips() throws Exception {
        JsonNode root = loadVectors();
        JsonNode vec = vectorByName(root.get("vectors"),
                "model row without a decoderManifestRef attribute (absent, not blank): SKIP");

        PerCarManifestResolver.Store store = storeFromVector(vec);
        long[] tick = {0L};
        PerCarManifestResolver resolver = new PerCarManifestResolver(store, () -> tick[0]);

        PerCarManifestResolver.Resolution r = resolver.resolve(vec.get("vin").asText());

        assertTrue("absent decoderManifestRef must SKIP (no baseline fallback)", r.skip);
        assertEquals("skipReason must name the missing ref",
                "model has no decoderManifestRef", r.skipReason);
        assertNull("baseName must be null: no ref resolved", r.baseName);
        assertNull("manifest must be null for SKIP", r.manifest);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Retire spec D3, Design § C mutants M1, M2, M25: a SKIP reads nothing past
    // the lookup that failed. Counting stores prove the baseline is never read.
    // ─────────────────────────────────────────────────────────────────────────

    /** Counting wrapper: records every pointer() base name and every object() key. */
    static final class CountingStore implements PerCarManifestResolver.Store {
        final PerCarManifestResolver.Store delegate;
        final List<String> pointerReads = new ArrayList<>();
        final List<String> objectReads  = new ArrayList<>();
        CountingStore(PerCarManifestResolver.Store delegate) { this.delegate = delegate; }
        @Override public Map<String, AttributeValue> vehicle(String v) { return delegate.vehicle(v); }
        @Override public List<Map<String, AttributeValue>> modelRows() { return delegate.modelRows(); }
        @Override public Map<String, AttributeValue> pointer(String b) {
            pointerReads.add(b);
            return delegate.pointer(b);
        }
        @Override public byte[] object(String k) {
            objectReads.add(k);
            return delegate.object(k);
        }
    }

    /** M1: no model on the vehicle → SKIP "no model", and no pointer is read (not even the baseline's). */
    @Test
    public void noModel_skipsAndReadsNoPointer() throws Exception {
        JsonNode root = loadVectors();
        JsonNode vec = vectorByName(root.get("vectors"), "vehicle row without modelManifestName: SKIP");
        assertNotNull("fixture: retired-base-v1 pointer must exist", vec.get("pointers").get("retired-base-v1"));
        assertNotNull("fixture: meridian-azimuth-v1 pointer must exist",
                vec.get("pointers").get("meridian-azimuth-v1"));

        CountingStore store = new CountingStore(storeFromVector(vec));
        PerCarManifestResolver resolver = new PerCarManifestResolver(store, () -> 0L);

        PerCarManifestResolver.Resolution r = resolver.resolve(vec.get("vin").asText());

        assertTrue("no model must SKIP", r.skip);
        assertEquals("skipReason", "no model", r.skipReason);
        assertEquals("no pointer may be read when the vehicle has no model; read " + store.pointerReads,
                0, store.pointerReads.size());
    }

    /** M2: the model's ref is unpublished → SKIP "<ref> not published"; the baseline pointer is never read. */
    @Test
    public void unpublishedRef_neverReadsBaselinePointer() throws Exception {
        JsonNode root = loadVectors();
        JsonNode vec = vectorByName(root.get("vectors"), "azimuth unpublished: SKIP, no fallback manifest");
        assertNotNull("fixture: only the retired-base-v1 pointer exists", vec.get("pointers").get("retired-base-v1"));
        assertNull("fixture: meridian-azimuth-v1 must be unpublished",
                vec.get("pointers").get("meridian-azimuth-v1"));

        CountingStore store = new CountingStore(storeFromVector(vec));
        PerCarManifestResolver resolver = new PerCarManifestResolver(store, () -> 0L);

        PerCarManifestResolver.Resolution r = resolver.resolve(vec.get("vin").asText());

        assertTrue("unpublished ref must SKIP", r.skip);
        assertEquals("skipReason", "meridian-azimuth-v1 not published", r.skipReason);
        assertFalse("pointer(\"retired-base-v1\") must never be read; read " + store.pointerReads,
                store.pointerReads.contains("retired-base-v1"));
        assertEquals("no object may be read; read " + store.objectReads, 0, store.objectReads.size());
    }

    /** M25: a pointer with only {syncId} → SKIP "pointer has no s3Key"; the legacy object is never read. */
    @Test
    public void pointerWithoutS3Key_readsNoObject() throws Exception {
        JsonNode root = loadVectors();
        JsonNode vec = vectorByName(root.get("vectors"), "pointer without s3Key: SKIP, the legacy key is not read");
        JsonNode wr = vec.get("pointers").get("meridian-windrose-v1");
        assertNotNull("fixture: windrose pointer must exist", wr);
        assertFalse("fixture: windrose pointer must have no s3Key", wr.has("s3Key"));
        assertTrue("fixture: an object must exist at the legacy key",
                vec.get("objects").has("fwe-config/DecoderManifest.bin"));

        CountingStore store = new CountingStore(storeFromVector(vec));
        PerCarManifestResolver resolver = new PerCarManifestResolver(store, () -> 0L);

        PerCarManifestResolver.Resolution r = resolver.resolve(vec.get("vin").asText());

        assertTrue("pointer without s3Key must SKIP", r.skip);
        assertEquals("skipReason", "pointer has no s3Key", r.skipReason);
        assertEquals("no object may be read when the pointer has no s3Key; read " + store.objectReads,
                0, store.objectReads.size());
    }

    /** Every SKIP logs DecoderManifestFetchFailed at ERROR: the no-vehicle-row case logs reason=no model. */
    @Test
    public void skipLogsFetchFailedWithReason() throws Exception {
        JsonNode root = loadVectors();
        JsonNode vec = vectorByName(root.get("vectors"), "no vehicle row: SKIP");
        String vin = vec.get("vin").asText();

        PerCarManifestResolver resolver = new PerCarManifestResolver(storeFromVector(vec), () -> 0L);

        Logger logger = (Logger) LogManager.getLogger(PerCarManifestResolver.class);
        ListAppender appender = new ListAppender();
        logger.addAppender(appender);
        try {
            resolver.resolve(vin);
            String expected = "DecoderManifestFetchFailed vehicle=" + vin + " reason=no model";
            boolean found = appender.events.stream().anyMatch(e ->
                    e.getLevel() == Level.ERROR
                    && e.getMessage().getFormattedMessage().contains(expected));
            assertTrue("SKIP must log '" + expected + "' at ERROR; log count=" + appender.events.size(), found);
        } finally {
            logger.removeAppender(appender);
        }
    }
}
