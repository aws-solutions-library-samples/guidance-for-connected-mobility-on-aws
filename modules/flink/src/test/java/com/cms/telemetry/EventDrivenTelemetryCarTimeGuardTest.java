package com.cms.telemetry;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.After;
import org.junit.AfterClass;
import org.junit.Before;
import org.junit.BeforeClass;
import org.junit.Test;
import redis.clients.jedis.Jedis;
import redis.clients.jedis.JedisPool;
import redis.clients.jedis.JedisPoolConfig;
import redis.clients.jedis.resps.StreamEntry;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.lang.reflect.Field;
import java.util.Arrays;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.TimeUnit;

import static org.junit.Assert.*;

/**
 * Tests for spec D6 / T8.1: EventDrivenTelemetryProcessor car-time guard.
 *
 * <p>When a record carries {@code signalTimes} (FWE path), each signal is written
 * to Redis only when its car-measured sample time is strictly newer than the stored
 * one.  The Lua script ({@code car_time_guard.lua}) enforces two guards:
 * <ul>
 *   <li>Clamp: a sample time later than {@code iotTs + 300 s} is clamped to
 *       {@code iotTs} (bad car clock ahead of IoT Core).</li>
 *   <li>Skip: a sample time older than {@code iotTs − live.max.age.seconds} is
 *       excluded from the live write (outside the plausibility window).</li>
 * </ul>
 * The sparkline stream (XADD) and geo index (GEOADD) take only advanced signals.
 * Records without {@code signalTimes} keep the existing blind-write behaviour.
 *
 * <p>Redis is started via {@code docker run redis:7.2.5} in {@link #setUpClass}.
 * Testcontainers 1.20.4 is on the classpath but cannot negotiate with Docker Desktop
 * 29.x (shaded docker-java uses API 1.21; Docker Desktop minimum is 1.40); we start
 * the container directly to satisfy "real Redis" without the broken negotiation layer.
 *
 * <p>Mutation guards:
 * <ul>
 *   <li>Comparison reversed ({@code >} → {@code <}): caught by
 *       {@link #older_does_not_advance} and {@link #equal_does_not_advance}.</li>
 *   <li>Clamp removed: caught by {@link #future_time_clamped_to_iot_ts}.</li>
 *   <li>F-M9 (legacy-path geo fallback removed): caught by
 *       {@link #legacy_path_writes_geo_and_meta}.</li>
 * </ul>
 *
 * <p>spec 2026-12-01-fwe-every-sample-stored T8.1
 */
public class EventDrivenTelemetryCarTimeGuardTest {

    // Redis container name and port are unique to avoid collisions with concurrent test runs
    // (e.g. two maven test sessions in different worktrees sharing the same Docker daemon).
    private static final String CONTAINER_NAME = "tc81-redis-guard-" + java.util.UUID.randomUUID().toString().replace("-", "").substring(0, 12);
    private static final int    REDIS_PORT;
    static {
        int port;
        try (java.net.ServerSocket ss = new java.net.ServerSocket(0)) {
            ss.setReuseAddress(true);
            port = ss.getLocalPort();
        } catch (java.io.IOException e) {
            port = 16379; // fallback
        }
        REDIS_PORT = port;
    }

    private static final ObjectMapper MAPPER = new ObjectMapper();

    // Test catalog: speed → "1", lat → "14", lng → "15"
    private static final Map<String, String> TEST_CATALOG = new HashMap<>();
    static {
        TEST_CATALOG.put("speed", "1");
        TEST_CATALOG.put("lat",   "14");
        TEST_CATALOG.put("lng",   "15");
    }

    // Realistic base IoT arrival timestamp (2023-ish epoch ms)
    private static final long IOT_TS = 1_700_000_000_000L;

    // liveMaxAgeSec used throughout: 100 s = 100,000 ms window
    private static final long MAX_AGE_SEC = 100L;

    // ── Container lifecycle ──────────────────────────────────────────────────

    @BeforeClass
    public static void setUpClass() throws Exception {
        // Start a real Redis 7.2.5 container with the docker CLI. Testcontainers 1.20.4's
        // shaded docker-java pings with API 1.21, below Docker Desktop 29.x's minimum (1.40),
        // so the CLI is used instead. Without Docker this fails loudly (no silent skip):
        // building modules/flink with tests needs Docker running.
        stopContainerIfRunning();
        Process p = new ProcessBuilder(
                "docker", "run", "--rm", "-d",
                "--name", CONTAINER_NAME,
                "-p", REDIS_PORT + ":6379",
                "redis:7.2.5")
                .inheritIO()
                .start();
        int rc = p.waitFor();
        if (rc != 0) throw new RuntimeException("docker run redis:7.2.5 failed (exit " + rc + ")");

        // Wait until Redis is ready (up to 15 s)
        JedisPoolConfig cfg = new JedisPoolConfig();
        cfg.setMaxTotal(4);
        cfg.setMaxIdle(2);
        JedisPool pool = new JedisPool(cfg, "localhost", REDIS_PORT, 15_000);
        long deadline = System.currentTimeMillis() + 15_000;
        while (System.currentTimeMillis() < deadline) {
            try (Jedis j = pool.getResource()) {
                j.ping();
                break;
            } catch (Exception ignored) {
                TimeUnit.MILLISECONDS.sleep(300);
            }
        }

        // Wire pool into the processor
        EventDrivenTelemetryProcessor.jedisPool = pool;

        // Load the Lua script into this Redis instance so EVALSHA works.
        try (Jedis j = pool.getResource()) {
            EventDrivenTelemetryProcessor.luaScriptSha =
                    j.scriptLoad(EventDrivenTelemetryProcessor.LUA_SCRIPT);
        }

        // Build a minimal catalog loader backed by the test catalog map.
        SignalCatalogLoader loader = new SignalCatalogLoader("test-table");
        Field f = SignalCatalogLoader.class.getDeclaredField("jsonFieldToId");
        f.setAccessible(true);
        f.set(loader, new HashMap<>(TEST_CATALOG));
        EventDrivenTelemetryProcessor.catalogLoader = loader;

        EventDrivenTelemetryProcessor.liveMaxAgeSec = MAX_AGE_SEC;
        // Prevent the catalog-reload-check from firing during tests (it would try DynamoDB).
        EventDrivenTelemetryProcessor.lastCatalogCheck = System.currentTimeMillis();
    }

    @Before
    public void flushRedis() {
        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            j.flushAll();
        }
    }

    @After
    public void clearUnmatchedFieldState() {
        EventDrivenTelemetryProcessor.LOGGED_UNMATCHED_FIELDS.clear();
        EventDrivenTelemetryProcessor.UNMATCHED_FIELD_COUNTS.clear();
    }

    @AfterClass
    public static void tearDownClass() throws Exception {
        if (EventDrivenTelemetryProcessor.jedisPool != null) {
            EventDrivenTelemetryProcessor.jedisPool.close();
            EventDrivenTelemetryProcessor.jedisPool = null;
        }
        EventDrivenTelemetryProcessor.catalogLoader  = null;
        EventDrivenTelemetryProcessor.luaScriptSha   = null;
        EventDrivenTelemetryProcessor.liveMaxAgeSec  = 172800L; // restore default
        EventDrivenTelemetryProcessor.lastCatalogCheck = 0;
        stopContainerIfRunning();
    }

    private static void stopContainerIfRunning() throws Exception {
        Process p = new ProcessBuilder("docker", "rm", "-f", CONTAINER_NAME)
                .start();
        p.waitFor(5, TimeUnit.SECONDS);
    }

    // ── Helper ──────────────────────────────────────────────────────────────

    /**
     * Build a JSON record for EventDrivenTelemetryProcessor.
     *
     * @param vehicleId   vehicle ID
     * @param iotTs       IoT arrival timestamp (epoch ms) — the "timestamp" field
     * @param signals     field → value (numeric Double or String)
     * @param signalTimes field → sample epoch ms, or null for the legacy (no-signalTimes) path
     */
    private static String buildJson(
            String vehicleId, long iotTs,
            Map<String, Object> signals,
            Map<String, Long> signalTimes) throws Exception {

        ObjectNode root = MAPPER.createObjectNode();
        root.put("vehicleId", vehicleId);
        root.put("timestamp", iotTs);
        root.put("source", "fleetwise");
        for (Map.Entry<String, Object> e : signals.entrySet()) {
            Object v = e.getValue();
            if (v instanceof Double)       root.put(e.getKey(), (Double) v);
            else if (v instanceof String)  root.put(e.getKey(), (String) v);
        }
        if (signalTimes != null) {
            ObjectNode st = MAPPER.createObjectNode();
            for (Map.Entry<String, Long> e : signalTimes.entrySet()) st.put(e.getKey(), e.getValue());
            root.set("signalTimes", st);
        }
        return MAPPER.writeValueAsString(root);
    }

    private static String sigKey(String vid)    { return "vehicle:" + vid + ":signals"; }
    private static String tsKey(String vid)     { return "vehicle:" + vid + ":timestamps"; }
    private static String streamKey(String vid) { return "vehicle:" + vid + ":stream"; }

    // ── Core guard tests ────────────────────────────────────────────────────

    /**
     * T8.1 req 1: newer sample time advances both value and timestamp.
     */
    @Test
    public void newer_signal_advances() throws Exception {
        long storedTs = IOT_TS - 10_000L;  // 10 s before arrival
        long sampleTs = IOT_TS - 5_000L;   // 5 s before arrival (newer)
        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            j.hset(tsKey("v1"),  "1", String.valueOf(storedTs));
            j.hset(sigKey("v1"), "1", "50.0");
        }
        String json = buildJson("v1", IOT_TS, Map.of("speed", 60.0), Map.of("speed", sampleTs));
        EventDrivenTelemetryProcessor.writeVehicleState("v1", json, "", "");

        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            assertEquals("value advanced",     "60.0",                 j.hget(sigKey("v1"), "1"));
            assertEquals("timestamp advanced", String.valueOf(sampleTs), j.hget(tsKey("v1"),  "1"));
        }
    }

    /**
     * T8.1 req 1: older sample time must NOT advance value or timestamp.
     *
     * <p>MUTANT: if the Lua comparison is reversed ({@code >} → {@code <}),
     * this test fails → mutation caught.
     */
    @Test
    public void older_does_not_advance() throws Exception {
        long storedTs = IOT_TS - 2_000L;   // stored: 2 s before arrival
        long sampleTs = IOT_TS - 8_000L;   // sample: 8 s before arrival (older → must NOT advance)
        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            j.hset(tsKey("v1"),  "1", String.valueOf(storedTs));
            j.hset(sigKey("v1"), "1", "original");
        }
        String json = buildJson("v1", IOT_TS, Map.of("speed", 99.9), Map.of("speed", sampleTs));
        EventDrivenTelemetryProcessor.writeVehicleState("v1", json, "", "");

        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            assertEquals("value unchanged",     "original",            j.hget(sigKey("v1"), "1"));
            assertEquals("timestamp unchanged", String.valueOf(storedTs), j.hget(tsKey("v1"), "1"));
        }
    }

    /**
     * T8.1 req 1: equal sample time must NOT advance (strictly greater required).
     */
    @Test
    public void equal_time_does_not_advance() throws Exception {
        long ts = IOT_TS - 3_000L;
        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            j.hset(tsKey("v1"),  "1", String.valueOf(ts));
            j.hset(sigKey("v1"), "1", "old_value");
        }
        String json = buildJson("v1", IOT_TS, Map.of("speed", 42.0), Map.of("speed", ts));
        EventDrivenTelemetryProcessor.writeVehicleState("v1", json, "", "");

        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            assertEquals("value unchanged (equal time)", "old_value", j.hget(sigKey("v1"), "1"));
        }
    }

    /**
     * T8.1 req 2 (clamp): a sample time later than iotTs + 300 s is clamped to iotTs.
     *
     * <p>Setup: stored time = iotTs + 50 s.  Provided sample time = iotTs + 400 s.
     * With clamp: effective time = iotTs, which is LESS than stored → no advance.
     * Without clamp (MUTANT): iotTs + 400 s > iotTs + 50 s → would advance → test fails.
     */
    @Test
    public void future_time_clamped_to_iot_ts() throws Exception {
        long storedTs = IOT_TS + 50_000L;   // stored: 50 s AFTER arrival
        long sampleTs = IOT_TS + 400_000L;  // 400 s after arrival → above clamp ceiling
        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            j.hset(tsKey("v1"),  "1", String.valueOf(storedTs));
            j.hset(sigKey("v1"), "1", "original");
        }
        String json = buildJson("v1", IOT_TS, Map.of("speed", 55.0), Map.of("speed", sampleTs));
        EventDrivenTelemetryProcessor.writeVehicleState("v1", json, "", "");

        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            // Clamped to iotTs (1_700_000_000_000) < storedTs (1_700_000_050_000) → not advanced
            assertEquals("clamped time ≤ stored → value unchanged", "original", j.hget(sigKey("v1"), "1"));
            assertEquals("clamped time ≤ stored → timestamp unchanged",
                    String.valueOf(storedTs), j.hget(tsKey("v1"), "1"));
        }
    }

    /**
     * T8.1 req 2 (too old): a sample time older than iotTs − maxAgeMs is skipped entirely.
     */
    @Test
    public void too_old_signal_skipped() throws Exception {
        // maxAgeMs = MAX_AGE_SEC * 1000 = 100,000 ms; ageFloor = IOT_TS - 100,000
        long sampleTs = IOT_TS - 100_001L;  // 1 ms below ageFloor → skip
        String json = buildJson("v1", IOT_TS, Map.of("speed", 70.0), Map.of("speed", sampleTs));
        EventDrivenTelemetryProcessor.writeVehicleState("v1", json, "", "");

        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            assertNull("too-old signal not written to signals",    j.hget(sigKey("v1"), "1"));
            assertNull("too-old signal not written to timestamps", j.hget(tsKey("v1"),  "1"));
            assertEquals("stream empty: nothing advanced", 0L, (long) j.xlen(streamKey("v1")));
        }
    }

    // ── Stream and geo tests ─────────────────────────────────────────────────

    /**
     * T8.1 req 3: sparkline stream receives only advanced signals.
     * Speed advances; lat does not (older sample time than stored).
     */
    @Test
    public void stream_contains_only_advanced_signals() throws Exception {
        long nowishTs = IOT_TS - 1_000L;
        long olderTs  = IOT_TS - 20_000L;
        // Pre-seed lat as very recent so the incoming (older) sample won't advance it
        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            j.hset(tsKey("v1"), "14", String.valueOf(IOT_TS - 500L));
        }
        Map<String, Object> sigs = new HashMap<>();
        sigs.put("speed", 80.0);
        sigs.put("lat",   37.5);
        Map<String, Long> st = new HashMap<>();
        st.put("speed", nowishTs);  // newer → advances
        st.put("lat",   olderTs);   // older than stored → does NOT advance
        String json = buildJson("v1", IOT_TS, sigs, st);
        EventDrivenTelemetryProcessor.writeVehicleState("v1", json, "", "");

        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            assertEquals("exactly 1 stream entry", 1L, (long) j.xlen(streamKey("v1")));
            List<StreamEntry> entries = j.xrevrange(streamKey("v1"), "+", "-", 1);
            assertFalse("stream entry exists", entries.isEmpty());
            Map<String, String> fields = entries.get(0).getFields();
            assertTrue("stream contains advanced speed (sigId 1)",  fields.containsKey("1"));
            assertFalse("stream does not contain lat (sigId 14)",   fields.containsKey("14"));
        }
    }

    /**
     * T8.1 req 3: GEOADD executed only when BOTH lat (sigId 14) and lng (sigId 15) advanced.
     * When only lat advances (lng has a newer stored time), no GEOADD.
     */
    @Test
    public void geo_not_updated_when_lng_not_advanced() throws Exception {
        long newerThan = IOT_TS - 500L;
        long sampleTs  = IOT_TS - 2_000L;
        // lng has a very recent stored time → will NOT advance
        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            j.hset(tsKey("v1"), "15", String.valueOf(newerThan));
        }
        Map<String, Object> sigs = new HashMap<>();
        sigs.put("lat", 37.7);
        sigs.put("lng", -122.4);
        Map<String, Long> st = new HashMap<>();
        st.put("lat", sampleTs);  // advances (no prior stored time for lat)
        st.put("lng", sampleTs);  // does NOT advance (stored time is newerThan)
        String json = buildJson("v1", IOT_TS, sigs, st);
        EventDrivenTelemetryProcessor.writeVehicleState("v1", json, "", "");

        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            // lat should have advanced
            assertEquals(String.valueOf(sampleTs), j.hget(tsKey("v1"), "14"));
            // but lng did not advance → no GEOADD
            assertNull("no geo entry when lng not advanced",
                    j.geopos("vehicle:locations", "v1").get(0));
        }
    }

    /**
     * T8.1 req 3: GEOADD executed when BOTH lat and lng advance.
     */
    @Test
    public void geo_updated_when_both_lat_lng_advance() throws Exception {
        long sampleTs = IOT_TS - 3_000L;
        Map<String, Object> sigs = new HashMap<>();
        sigs.put("lat", 37.7749);
        sigs.put("lng", -122.4194);
        Map<String, Long> st = new HashMap<>();
        st.put("lat", sampleTs);
        st.put("lng", sampleTs);
        String json = buildJson("v1", IOT_TS, sigs, st);
        EventDrivenTelemetryProcessor.writeVehicleState("v1", json, "", "");

        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            List<redis.clients.jedis.GeoCoordinate> pos = j.geopos("vehicle:locations", "v1");
            assertNotNull("geo entry created", pos);
            assertFalse("geo entry non-empty", pos.isEmpty());
            assertNotNull("geo coordinate present", pos.get(0));
        }
    }

    // ── req 4: ENVELOPE_KEYS ────────────────────────────────────────────────

    /**
     * T8.1 req 4: vehicleTime and signalTimes are in ENVELOPE_KEYS and do not trigger
     * unmatched-field warnings.
     */
    @Test
    public void vehicleTime_and_signalTimes_are_envelope_keys() {
        assertTrue("vehicleTime in ENVELOPE_KEYS",
                EventDrivenTelemetryProcessor.ENVELOPE_KEYS.contains("vehicleTime"));
        assertTrue("signalTimes in ENVELOPE_KEYS",
                EventDrivenTelemetryProcessor.ENVELOPE_KEYS.contains("signalTimes"));
    }

    // ── Legacy path: records without signalTimes unchanged ──────────────────

    /**
     * T8.1 req 5: a record without signalTimes takes the legacy (blind-write) path.
     * All signals are written with IoT-arrival wall-clock timestamps.
     */
    @Test
    public void record_without_signal_times_uses_legacy_blind_write() throws Exception {
        String json = buildJson("v2", IOT_TS, Map.of("speed", 45.0), null /* no signalTimes */);
        EventDrivenTelemetryProcessor.writeVehicleState("v2", json, "", "");

        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            assertEquals("speed value written", "45.0", j.hget(sigKey("v2"), "1"));
            String ts = j.hget(tsKey("v2"), "1");
            assertNotNull("timestamp written for legacy path", ts);
            long tsMs = Long.parseLong(ts);
            assertTrue("timestamp is recent", tsMs > IOT_TS - 60_000L);
            assertEquals("stream entry written", 1L, (long) j.xlen(streamKey("v2")));
        }
    }

    /**
     * T8.1 req 5: FWE and legacy paths write to the same Redis key scheme (sigId strings),
     * so downstream readers are unaffected.
     */
    @Test
    public void fwe_and_legacy_use_same_redis_key_scheme() throws Exception {
        String legacyJson = buildJson("vlegacy", IOT_TS, Map.of("speed", 1.0), null);
        EventDrivenTelemetryProcessor.writeVehicleState("vlegacy", legacyJson, "", "");

        String fweJson = buildJson("vfwe", IOT_TS,
                Map.of("speed", 1.0), Map.of("speed", IOT_TS - 1_000L));
        EventDrivenTelemetryProcessor.writeVehicleState("vfwe", fweJson, "", "");

        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            assertEquals("legacy sigId key", "1.0", j.hget(sigKey("vlegacy"), "1"));
            assertEquals("fwe sigId key",    "1.0", j.hget(sigKey("vfwe"),    "1"));
            assertNotNull("legacy timestamp", j.hget(tsKey("vlegacy"), "1"));
            assertNotNull("fwe timestamp",    j.hget(tsKey("vfwe"),    "1"));
        }
    }

    // ── Lua script resource presence ────────────────────────────────────────

    /**
     * The LUA_SCRIPT static initializer must have loaded a non-empty Lua script.
     * Failure here means car_time_guard.lua is missing from the classpath.
     */
    @Test
    public void lua_script_resource_loaded() {
        assertNotNull("LUA_SCRIPT not null", EventDrivenTelemetryProcessor.LUA_SCRIPT);
        assertFalse("LUA_SCRIPT not empty", EventDrivenTelemetryProcessor.LUA_SCRIPT.trim().isEmpty());
        assertTrue("LUA_SCRIPT contains clamp sentinel",
                EventDrivenTelemetryProcessor.LUA_SCRIPT.contains("clampCeil"));
        assertTrue("LUA_SCRIPT contains ageFloor sentinel",
                EventDrivenTelemetryProcessor.LUA_SCRIPT.contains("ageFloor"));
    }

    // ── MUST-1: live.max.age.seconds reaches the TaskManager via local capture ──

    /**
     * T8.1 / F11.3 MUST-1: {@code live.max.age.seconds} must be captured as a local in
     * {@code execute()} and passed to {@code writeVehicleState} rather than read from
     * the static field.  The static field's value on the TaskManager is the class default
     * (172800); reading it inside the lambda would silently ignore the deployment property.
     *
     * <p>Test: call {@code writeVehicleState} with a custom {@code liveMaxAgeSec} of 10 s.
     * A sample at {@code iotTs − 20 000 ms} (20 s before arrival) is outside the 10 s
     * window and must NOT be written.  With the static default of 172800 s it would be
     * written, so this test fails if the static field is read instead of the parameter.
     */
    @Test
    public void liveMaxAgeSec_captured_as_local_reaches_writeFwePath() throws Exception {
        long customMaxAgeSec = 10L;    // 10-second window for this test
        long iotTs           = IOT_TS;
        long sampleTs        = iotTs - 20_000L;  // 20 s before arrival → outside 10 s window

        String json = buildJson("v-maxage", iotTs, Map.of("speed", 55.0), Map.of("speed", sampleTs));
        // Call the 5-argument overload: liveMaxAgeSec = 10 s.
        EventDrivenTelemetryProcessor.writeVehicleState("v-maxage", json, "", "", customMaxAgeSec);

        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            assertNull("sample outside 10 s window must not be written (liveMaxAgeSec captured as local)",
                    j.hget(sigKey("v-maxage"), "1"));
        }
    }

    // ── MUST-2: stale ignitionOn=false must NOT remove car from geo set ──

    /**
     * T8.1 / F11.3 MUST-2: a stale upload whose {@code ignitionOn=false} sample time is
     * older than the stored timestamp must NOT remove the vehicle from {@code vehicle:locations}.
     *
     * <p>Setup: seed a recent ignition timestamp so the new upload's older sample cannot
     * advance the signal.  GEOADD the vehicle first.  Then send an FWE record with
     * {@code ignitionOn=false} at an older sample time.  The car must remain in the geo set.
     */
    @Test
    public void stale_ignitionOn_false_does_not_remove_car_from_geo() throws Exception {
        // Seed: very recent ignition timestamp and an existing geo entry.
        String ignitionSigId = "16"; // must match the test catalog — not registered, so catalog.get("ignitionOn") = null → ZREM never fires
        // We use a catalog that maps "ignitionOn" → "16"
        SignalCatalogLoader loader = new SignalCatalogLoader("test-table");
        java.lang.reflect.Field f = SignalCatalogLoader.class.getDeclaredField("jsonFieldToId");
        f.setAccessible(true);
        Map<String, String> cat = new HashMap<>(TEST_CATALOG);
        cat.put("ignitionOn", "16");
        f.set(loader, cat);
        EventDrivenTelemetryProcessor.catalogLoader = loader;

        long recentStoredTs = IOT_TS - 500L;  // stored ts for ignitionOn: 0.5 s before arrival
        long staleTs        = IOT_TS - 10_000L; // stale upload's ignitionOn sample: 10 s before arrival → older → will not advance

        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            // Seed the stored ignition timestamp to be more recent than the incoming sample
            j.hset(tsKey("v-ign"), "16", String.valueOf(recentStoredTs));
            // Seed the car in the geo index
            j.geoadd("vehicle:locations", -122.4, 37.7, "v-ign");
        }

        // FWE record: ignitionOn=false at a STALE sample time (older than stored)
        ObjectNode root = MAPPER.createObjectNode();
        root.put("vehicleId", "v-ign");
        root.put("timestamp", IOT_TS);
        root.put("source", "fleetwise");
        root.put("ignitionOn", false);
        root.put("speed", 0.0);
        ObjectNode st = MAPPER.createObjectNode();
        st.put("ignitionOn", staleTs);  // stale → signal will NOT advance
        st.put("speed", IOT_TS - 2_000L);
        root.set("signalTimes", st);
        String json = MAPPER.writeValueAsString(root);

        try {
            EventDrivenTelemetryProcessor.writeVehicleState("v-ign", json, "", "", MAX_AGE_SEC);

            try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
                assertNotNull("stale ignitionOn=false must NOT remove car from geo set",
                        j.geopos("vehicle:locations", "v-ign").get(0));
            }
        } finally {
            // Restore original catalog so a test failure here does not leak ignitionOn mapping.
            SignalCatalogLoader orig = new SignalCatalogLoader("test-table");
            java.lang.reflect.Field f2 = SignalCatalogLoader.class.getDeclaredField("jsonFieldToId");
            f2.setAccessible(true);
            f2.set(orig, new HashMap<>(TEST_CATALOG));
            EventDrivenTelemetryProcessor.catalogLoader = orig;
        }
    }

    // ── MUST-2b: advanced ignitionOn=false removes car from geo set ─────────

    /**
     * T8.1 / F12.1 MUST-2b (L-M1b): when the ignition signal advances to off, the car MUST
     * be removed from {@code vehicle:locations}.
     *
     * <p>Setup: seed a car in the geo set with an old ignition timestamp.  Send an FWE record
     * with {@code ignitionOn=false} at a sample time NEWER than the stored timestamp — so the
     * signal advances.  The car must be removed.
     *
     * <p>MUTANT L-M1b: remove the ignition gate entirely (never ZREM) → geopos is non-null →
     * this test fails.
     */
    @Test
    public void ignitionOn_false_advanced_removes_car_from_geo() throws Exception {
        SignalCatalogLoader loader = new SignalCatalogLoader("test-table");
        java.lang.reflect.Field f = SignalCatalogLoader.class.getDeclaredField("jsonFieldToId");
        f.setAccessible(true);
        Map<String, String> cat = new HashMap<>(TEST_CATALOG);
        cat.put("ignitionOn", "16");
        f.set(loader, cat);
        EventDrivenTelemetryProcessor.catalogLoader = loader;

        // Stored ignition time is older; fresh sample advances it.
        long oldStoredTs  = IOT_TS - 10_000L; // 10 s before arrival
        long freshSampleTs = IOT_TS - 500L;    // 0.5 s before arrival → newer → will advance

        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            j.hset(tsKey("v-ign-off"), "16", String.valueOf(oldStoredTs));
            j.geoadd("vehicle:locations", -122.4, 37.7, "v-ign-off");
        }

        // FWE record: ignitionOn=false at a FRESH sample time (newer than stored)
        ObjectNode root = MAPPER.createObjectNode();
        root.put("vehicleId", "v-ign-off");
        root.put("timestamp", IOT_TS);
        root.put("source", "fleetwise");
        root.put("ignitionOn", false);
        ObjectNode st = MAPPER.createObjectNode();
        st.put("ignitionOn", freshSampleTs);  // fresh → signal WILL advance
        root.set("signalTimes", st);
        String json = MAPPER.writeValueAsString(root);

        try {
            EventDrivenTelemetryProcessor.writeVehicleState("v-ign-off", json, "", "", MAX_AGE_SEC);

            try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
                assertNull("advanced ignitionOn=false MUST remove car from geo set",
                        j.geopos("vehicle:locations", "v-ign-off").get(0));
            }
        } finally {
            SignalCatalogLoader orig = new SignalCatalogLoader("test-table");
            java.lang.reflect.Field f2 = SignalCatalogLoader.class.getDeclaredField("jsonFieldToId");
            f2.setAccessible(true);
            f2.set(orig, new HashMap<>(TEST_CATALOG));
            EventDrivenTelemetryProcessor.catalogLoader = orig;
        }
    }

    // ── MUST-1: factory serialisation uses captured liveMaxAgeSec ────────────

    /**
     * T8.1 / F12.1 MUST-1 (L-M2): {@link EventDrivenTelemetryProcessor#redisWriter} captures
     * its {@code liveMaxAgeSec} argument, not the static field.  After Java-serialising and
     * deserialising the function (as Flink ships it to a TaskManager), the deserialised copy
     * must use the constructor value (10 s), not the current static value (172800 s).
     *
     * <p>MUTANT L-M2: change the factory to read the static {@code liveMaxAgeSec} at map
     * time instead of the captured field → the 20 s old sample is written (static 172800 s
     * is a wider window) → this test fails.
     */
    @Test
    public void redisWriter_factory_serialized_uses_captured_liveMaxAgeSec() throws Exception {
        // Ensure the static is at default; the factory must NOT use it.
        long savedMaxAge = EventDrivenTelemetryProcessor.liveMaxAgeSec;
        EventDrivenTelemetryProcessor.liveMaxAgeSec = 172800L;

        long iotTs    = IOT_TS;
        long sampleTs = iotTs - 20_000L;  // 20 s before arrival → outside the 10 s window

        // speed is 20 s old (outside the 10 s window); lat is 5 s old (inside it). The in-window
        // write proves the deserialised writer still writes (R-TRANSIENT, R-NOOP, R-HOST,
        // review-g6-8-java-cycle3.md Warning).
        String json = buildJson("v-factory", iotTs,
                Map.of("speed", 55.0, "lat", 30.5),
                Map.of("speed", sampleTs, "lat", iotTs - 5_000L));

        try {
            // Build the factory function with a 10-second window and round-trip it through Java
            // serialisation (InstantiationUtil — same mechanism Flink uses for TaskManager shipping).
            org.apache.flink.api.common.functions.MapFunction<String, String> fn =
                    EventDrivenTelemetryProcessor.redisWriter("localhost", "", 10L);
            byte[] bytes = org.apache.flink.util.InstantiationUtil.serializeObject(fn);
            @SuppressWarnings("unchecked")
            org.apache.flink.api.common.functions.MapFunction<String, String> fn2 =
                    org.apache.flink.util.InstantiationUtil.deserializeObject(
                            bytes, EventDrivenTelemetryProcessor.class.getClassLoader());

            // Invoke: rHost="localhost" is non-empty so writeVehicleState is called;
            // jedisPool is already set by setUpClass, so the existing pool is reused.
            // The Lua age guard rejects the 20 s old sample with a 10 s window.
            fn2.map(json);

            try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
                assertNull("sample outside 10 s window must be skipped after deserialisation (L-M2)",
                        j.hget(sigKey("v-factory"), "1"));
                assertEquals("sample inside the 10 s window is written by the deserialised writer",
                        "30.5", j.hget(sigKey("v-factory"), "14"));
            }
        } finally {
            EventDrivenTelemetryProcessor.liveMaxAgeSec = savedMaxAge;
        }
    }

    // ── MUST-6: legacy-path geo and meta writes ──────────────────────────────

    /**
     * T8.1 / F11.3 MUST-6 (F-M9): a record without {@code signalTimes} takes the legacy
     * (blind-write) path.  The geo index (GEOADD from last-known-state fallback) and meta
     * hash must be written exactly as before T8.1.
     *
     * <p>MUTANT F-M9: remove the legacy-path geo fallback read (the separate Jedis read
     * that fetches the stored lat/lng when the incoming message does not carry them) →
     * the geo entry is absent after the write → this test fails.
     */
    @Test
    public void legacy_path_writes_geo_and_meta() throws Exception {
        long sampleTs = IOT_TS - 1_000L;

        // Seed the last-known lat/lng in the signal hash (the fallback read reads from here).
        String latSigId = "14";
        String lngSigId = "15";
        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            j.hset(sigKey("v-legacy"), latSigId, "37.7749");
            j.hset(sigKey("v-legacy"), lngSigId, "-122.4194");
        }

        // Send a legacy-path record (no signalTimes): only carries speed, not lat/lng.
        // Use source="simulator" to match the legacy path's default meta.source check.
        ObjectNode legacyRoot = MAPPER.createObjectNode();
        legacyRoot.put("vehicleId", "v-legacy");
        legacyRoot.put("timestamp", IOT_TS);
        legacyRoot.put("source", "simulator");
        legacyRoot.put("speed", 42.0);
        // No signalTimes → legacy (blind-write) path
        String json = MAPPER.writeValueAsString(legacyRoot);
        EventDrivenTelemetryProcessor.writeVehicleState("v-legacy", json, "", "", MAX_AGE_SEC);

        try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
            // 1. Signal value written
            assertEquals("speed value written (legacy path)", "42.0", j.hget(sigKey("v-legacy"), "1"));

            // 2. Meta written
            assertNotNull("meta.lastSeenAt written", j.hget("vehicle:v-legacy:meta", "lastSeenAt"));
            assertEquals("meta.source is simulator", "simulator", j.hget("vehicle:v-legacy:meta", "source"));

            // 3. Geo entry written via last-known-state fallback read (F-M9 guard).
            java.util.List<redis.clients.jedis.GeoCoordinate> pos = j.geopos("vehicle:locations", "v-legacy");
            assertNotNull("geo entry exists (legacy path with fallback read)", pos);
            assertFalse("geo entry non-empty", pos.isEmpty());
            assertNotNull("geo coordinate non-null (fallback read used stored lat/lng)", pos.get(0));
        }
    }

    // ── Catalog not loaded: fail closed, decode nothing ─────────────────────

    /**
     * When no catalog load has succeeded (DynamoDB unreachable at startup), a record is not decoded
     * at all: no signal, timestamp, meta or geo write, and no field counted as missing from the
     * catalog. The old code decoded against a hard-coded fallback whose IDs belong to other signals
     * (issues/2026-12-07-flink-catalog-fallback-map-wrong-ids).
     *
     * <p>MUTANT F1 (fallback restored, speed → "1"): the signal hash gets field 1 → fails.
     * MUTANT F3 (isLoaded guard removed): every field is counted as unmatched → fails.
     */
    @Test
    public void unloaded_catalog_decodes_nothing() throws Exception {
        SignalCatalogLoader unloaded = new SignalCatalogLoader("test-table") {
            @Override
            List<Map<String, software.amazon.awssdk.services.dynamodb.model.AttributeValue>> scanActiveRows() {
                throw new RuntimeException("DynamoDB unreachable (test)");
            }
        };
        unloaded.load(null);
        assertFalse(unloaded.isLoaded());
        SignalCatalogLoader prev = EventDrivenTelemetryProcessor.catalogLoader;
        EventDrivenTelemetryProcessor.catalogLoader = unloaded;
        EventDrivenTelemetryProcessor.lastCatalogCheck = System.currentTimeMillis();
        long dropsBefore = EventDrivenTelemetryProcessor.CATALOG_NOT_LOADED_DROPS.get();

        ObjectNode root = MAPPER.createObjectNode();
        root.put("vehicleId", "v-nocat");
        root.put("timestamp", IOT_TS);
        root.put("source", "simulator");
        root.put("speed", 42.0);
        root.put("lat", 37.7749);
        root.put("lng", -122.4194);
        String json = MAPPER.writeValueAsString(root);
        try {
            EventDrivenTelemetryProcessor.writeVehicleState("v-nocat", json, "", "", MAX_AGE_SEC);

            try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
                assertFalse("no signal written without a loaded catalog", j.exists(sigKey("v-nocat")));
                assertFalse("no timestamps written", j.exists(tsKey("v-nocat")));
                assertFalse("no meta written", j.exists("vehicle:v-nocat:meta"));
                assertNull("no geo entry", j.geopos("vehicle:locations", "v-nocat").get(0));
            }
            assertTrue("no field counted as missing from the catalog",
                    EventDrivenTelemetryProcessor.UNMATCHED_FIELD_COUNTS.isEmpty());
            assertEquals(dropsBefore + 1, EventDrivenTelemetryProcessor.CATALOG_NOT_LOADED_DROPS.get());
        } finally {
            EventDrivenTelemetryProcessor.catalogLoader = prev;
        }
    }

    /**
     * Failing closed must not be permanent: after a failed first load, the next record past the check
     * interval reloads the catalog, and once that load succeeds the same record is decoded under the
     * catalog's ID.
     *
     * <p>MUTANT R1 (retry only when already loaded) and R2 ({@code checkForUpdates} skips the load
     * while unloaded): nothing is ever decoded again → fails.
     */
    @Test
    public void processor_recovers_after_a_failed_first_load() throws Exception {
        java.util.Deque<Boolean> scans = new java.util.ArrayDeque<>(List.of(false, true));   // fail, then succeed
        SignalCatalogLoader recovering = new SignalCatalogLoader("test-table") {
            @Override
            List<Map<String, software.amazon.awssdk.services.dynamodb.model.AttributeValue>> scanActiveRows() {
                if (!scans.removeFirst()) throw new RuntimeException("DynamoDB unreachable (test)");
                Map<String, software.amazon.awssdk.services.dynamodb.model.AttributeValue> row = new HashMap<>();
                row.put("json_field", software.amazon.awssdk.services.dynamodb.model.AttributeValue.builder().s("speed").build());
                row.put("signal_id", software.amazon.awssdk.services.dynamodb.model.AttributeValue.builder().n("66").build());
                return List.of(row);
            }
        };
        recovering.load(null);
        assertFalse(recovering.isLoaded());
        SignalCatalogLoader prev = EventDrivenTelemetryProcessor.catalogLoader;
        EventDrivenTelemetryProcessor.catalogLoader = recovering;
        EventDrivenTelemetryProcessor.lastCatalogCheck = 0;   // the check interval has passed

        ObjectNode root = MAPPER.createObjectNode();
        root.put("vehicleId", "v-recover");
        root.put("timestamp", IOT_TS);
        root.put("source", "simulator");
        root.put("speed", 42.0);
        String json = MAPPER.writeValueAsString(root);
        try {
            EventDrivenTelemetryProcessor.writeVehicleState("v-recover", json, "", "", MAX_AGE_SEC);

            assertTrue("the reload ran and succeeded", recovering.isLoaded());
            assertTrue("both scripted scans were used", scans.isEmpty());
            try (Jedis j = EventDrivenTelemetryProcessor.jedisPool.getResource()) {
                assertEquals("speed decoded under its catalog ID", "42.0", j.hget(sigKey("v-recover"), "66"));
            }
        } finally {
            EventDrivenTelemetryProcessor.catalogLoader = prev;
            // Keep later tests from reloading the reflection-built loader, which would call DynamoDB.
            EventDrivenTelemetryProcessor.lastCatalogCheck = System.currentTimeMillis();
        }
    }
}
