package com.cms.telemetry;

import org.apache.flink.util.Collector;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.*;

import static org.junit.Assert.*;

/**
 * Group 3 tests for MaintenanceProcessor's uds_dtc branch.
 *
 * 6 cases:
 *   1. writesAlertAndHistory — feed a uds_dtc record with known catalog mapping; assert one DDB
 *      write to maintenance-alerts + one to dtc-history with correct fields.
 *   2. dedupsWithinTrip — same (vehicleId, tripId, code) twice; assert exactly one alert + one history.
 *   3. noDedupAcrossTrips — same (vehicleId, code) but different tripId; assert two alerts + two history.
 *   4. skipsUnknownCode — code with no event-catalog mapping; assert no writes.
 *   5. resolvesTripIdFromActiveTripsTable — record without tripId; mock trips table returns active trip;
 *      assert resulting rows have the resolved tripId.
 *   6. doesNotTriggerThresholdPath — uds_dtc record through flatMap; assert dtc_codes_active
 *      threshold path does not fire (no extra OPEN-status alerts from EventCatalogEvaluator).
 *
 * Follows conventions in MaintenanceProcessorTripIdTest and MaintenanceProcessorOEMCanonicalDtcTest.
 */
public class MaintenanceProcessorUdsDtcTest {

    private static final Collector<String> NO_OP = new Collector<String>() {
        @Override public void collect(String record) {}
        @Override public void close() {}
    };

    private static final String TABLE        = "cms-test-storage-maintenance-alerts";
    private static final String TRIPS_TABLE  = "cms-test-storage-trips";
    private static final String VEHICLE_ID   = "V-UDS-TEST";
    private static final String TRIP_ID      = "trip-uds-001";
    private static final String TRIP_ID_2    = "trip-uds-002";
    // Catalog entry: C1234 → "maintenance.brake_system_fault" (event_id), severity P1 → HIGH
    private static final String DTC_CODE     = "C1234";
    private static final String EVENT_ID     = "maintenance.brake_system_fault";
    private static final String SEVERITY_HINT = "P1"; // maps to HIGH

    /**
     * DDB stub that captures puts + supports scan seeding.
     * Handles:
     *   - putItem: captures to list
     *   - scan: returns seeded rows (catalog rows for loadDtcCodeToEventId / loadDtcSeverityForUds)
     *           OR seeded trip rows for resolveActiveTrip
     *   - query: returns empty (no OEM1 rows needed)
     */
    private static class CapturingDdb implements DynamoDbClient {
        final List<Map<String, AttributeValue>> putItems = new ArrayList<>();
        /** Captured UpdateItemRequests — used by update-path assertions. */
        final List<UpdateItemRequest> capturedUpdateRequests = new ArrayList<>();
        /** Active DTC rows returned by query() for the dtc-history GSI look-up in upsertActiveDtc. */
        private final List<Map<String, AttributeValue>> activeDtcRows = new ArrayList<>();
        /** scan rows keyed by table substring for routing. */
        private final List<Map<String, AttributeValue>> catalogRows = new ArrayList<>();
        private final List<Map<String, AttributeValue>> tripRows    = new ArrayList<>();

        void seedCatalogEntry(String dtcCode, String eventId, String severityHint) {
            Map<String, AttributeValue> row = new HashMap<>();
            row.put("dtc_code",      AttributeValue.builder().s(dtcCode).build());
            row.put("event_id",      AttributeValue.builder().s(eventId).build());
            row.put("severity_hint", AttributeValue.builder().s(severityHint).build());
            catalogRows.add(row);
        }

        void seedActiveTrip(String vehicleId, String tripId) {
            Map<String, AttributeValue> row = new HashMap<>();
            row.put("vehicleId", AttributeValue.builder().s(vehicleId).build());
            row.put("tripId",    AttributeValue.builder().s(tripId).build());
            row.put("status",    AttributeValue.builder().s("ACTIVE").build());
            tripRows.add(row);
        }

        /**
         * Seed an ACTIVE dtc-history row that query() will return when upsertActiveDtc
         * probes the active-code-index GSI. The row must carry at minimum: vehicleId,
         * timestamp (N), source, status=ACTIVE, and activeCode matching the DTC being
         * tested. Any operator-owned fields (dtcId, relatedServiceId) placed here
         * represent the existing stored state that the UPDATE must not clobber.
         */
        void seedActiveDtcRow(Map<String, AttributeValue> row) {
            activeDtcRows.add(new HashMap<>(row));
        }

        /** All maintenance-alert rows, keyed by alertId — enforces attribute_not_exists(alertId). */
        final Map<String, Map<String, AttributeValue>> alertsById = new LinkedHashMap<>();
        /** dtc-history rows keyed by "vehicleId|timestampMs" — enforces attribute_not_exists on PUT. */
        private final Map<String, Map<String, AttributeValue>> dtcHistoryByKey = new LinkedHashMap<>();

        @Override
        public PutItemResponse putItem(PutItemRequest req) {
            Map<String, AttributeValue> item = new HashMap<>(req.item());
            // Enforce attribute_not_exists(alertId) on maintenance-alerts puts.
            if (req.tableName() != null && req.tableName().endsWith("-storage-maintenance-alerts")) {
                String alertId = item.get("alertId") != null ? item.get("alertId").s() : null;
                if ("attribute_not_exists(alertId)".equals(req.conditionExpression())
                        && alertId != null && alertsById.containsKey(alertId)) {
                    throw ConditionalCheckFailedException.builder()
                            .message("The conditional request failed (CapturingDdb: alertId exists)").build();
                }
                if (alertId != null) alertsById.put(alertId, item);
            }
            // Enforce attribute_not_exists(vehicleId) on dtc-history puts.
            if (req.tableName() != null && req.tableName().endsWith("-storage-dtc-history")) {
                AttributeValue vid = item.get("vehicleId");
                AttributeValue ts  = item.get("timestamp");
                if (vid != null && ts != null) {
                    String key = vid.s() + "|" + ts.n();
                    if ("attribute_not_exists(vehicleId)".equals(req.conditionExpression())
                            && dtcHistoryByKey.containsKey(key)) {
                        throw ConditionalCheckFailedException.builder()
                                .message("The conditional request failed (CapturingDdb: dtcHistory key taken)").build();
                    }
                    dtcHistoryByKey.put(key, item);
                }
            }
            putItems.add(item);
            return PutItemResponse.builder().build();
        }

        @Override
        public GetItemResponse getItem(GetItemRequest req) {
            AttributeValue vid = req.key().get("vehicleId");
            AttributeValue ts  = req.key().get("timestamp");
            if (vid != null && ts != null && req.tableName() != null
                    && req.tableName().endsWith("-storage-dtc-history")) {
                String key = vid.s() + "|" + ts.n();
                Map<String, AttributeValue> row = dtcHistoryByKey.get(key);
                return row == null ? GetItemResponse.builder().build()
                        : GetItemResponse.builder().item(new HashMap<>(row)).build();
            }
            return GetItemResponse.builder().build();
        }

        @Override
        public ScanResponse scan(ScanRequest req) {
            // Route by table name: event-catalog → catalog rows; trips → trip rows
            String t = req.tableName();
            // Test hook: arm `throwNextCatalogScan` to make the *next* event-catalog
            // scan call throw, simulating a transient DDB throttle/error during
            // cache cold-start. Used by the cache-poisoning regression test.
            if (throwNextCatalogScan && t != null && t.contains("-event-catalog")) {
                throwNextCatalogScan = false; // single-shot
                throw software.amazon.awssdk.services.dynamodb.model.DynamoDbException.builder()
                        .message("simulated transient DDB throttle (test)").build();
            }
            if (t != null && t.contains("-event-catalog")) {
                return ScanResponse.builder().items(new ArrayList<>(catalogRows)).build();
            }
            if (t != null && t.contains("-trips")) {
                return ScanResponse.builder().items(new ArrayList<>(tripRows)).build();
            }
            return ScanResponse.builder().items(Collections.emptyList()).build();
        }

        boolean throwNextCatalogScan = false;

        @Override
        public QueryResponse query(QueryRequest req) {
            // Return seeded active DTC rows for the GSI probe in upsertActiveDtc.
            // All other queries (OEM1 canonical, etc.) return empty as before.
            if (!activeDtcRows.isEmpty()) {
                return QueryResponse.builder().items(new ArrayList<>(activeDtcRows)).build();
            }
            return QueryResponse.builder().items(Collections.emptyList()).build();
        }

        @Override
        public UpdateItemResponse updateItem(UpdateItemRequest req) {
            capturedUpdateRequests.add(req);
            // Return attributes only when ALL_OLD was explicitly requested (production semantic).
            // Returning attributes unconditionally masked M-R1 (drop ALL_OLD): without the
            // returnValues clause DynamoDB returns nothing, so oldSeverity would be null.
            if (req.returnValues() == ReturnValue.ALL_OLD && !updateReturnAttributes.isEmpty()) {
                return UpdateItemResponse.builder().attributes(new HashMap<>(updateReturnAttributes)).build();
            }
            return UpdateItemResponse.builder().build();
        }

        /** Attributes returned as ALL_OLD on the next UpdateItem call (one-shot). */
        Map<String, AttributeValue> updateReturnAttributes = new HashMap<>();

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    private MaintenanceProcessor.MaintenanceHandler handler;
    private CapturingDdb ddb;

    @Before
    public void setUp() throws Exception {
        ddb = new CapturingDdb();
        // Clear the static TRIP_CACHE between tests
        Field cacheField = MaintenanceProcessor.MaintenanceHandler.class.getDeclaredField("TRIP_CACHE");
        cacheField.setAccessible(true);
        ((Map<?, ?>) cacheField.get(null)).clear();
        // Clear the static catalog caches between tests
        clearStaticCache("DTC_CODE_TO_EVENT_ID_CACHE");
        clearStaticCache("DTC_SEVERITY_CACHE_MP");
    }

    private void clearStaticCache(String fieldName) throws Exception {
        try {
            Field f = MaintenanceProcessor.MaintenanceHandler.class.getDeclaredField(fieldName);
            f.setAccessible(true);
            f.set(null, null);
        } catch (NoSuchFieldException ignored) {}
    }

    private void buildHandler(String tripsTable) throws Exception {
        handler = new MaintenanceProcessor.MaintenanceHandler(TABLE, null, tripsTable);
        injectDdb();
    }

    private void injectDdb() throws Exception {
        Field f = MaintenanceProcessor.MaintenanceHandler.class.getDeclaredField("dynamoDbClient");
        f.setAccessible(true);
        f.set(handler, ddb);
    }

    private void callFlatMap(String json) throws Exception {
        Method m = MaintenanceProcessor.MaintenanceHandler.class.getDeclaredMethod(
                "flatMap", String.class, Collector.class);
        m.setAccessible(true);
        m.invoke(handler, json, NO_OP);
    }

    private static String udsDtcJson(String vehicleId, String tripId, String dtcCode) {
        return udsDtcJsonAtTs(vehicleId, tripId, dtcCode, "1749067957000");
    }

    private static String udsDtcJsonAtTs(String vehicleId, String tripId, String dtcCode, String timestampMs) {
        StringBuilder sb = new StringBuilder();
        sb.append("{\"record_kind\":\"uds_dtc\"");
        sb.append(",\"vehicleId\":\"").append(vehicleId).append("\"");
        sb.append(",\"vin\":\"VINTEST001\"");
        sb.append(",\"timestamp\":\"").append(timestampMs).append("\"");
        sb.append(",\"source\":\"fleetwise\"");
        sb.append(",\"dtc_code\":\"").append(dtcCode).append("\"");
        sb.append(",\"system\":\"CHASSIS\"");
        sb.append(",\"signal_name\":\"Vehicle.ECU1.DTC_INFO\"");
        if (tripId != null) sb.append(",\"tripId\":\"").append(tripId).append("\"");
        sb.append("}");
        return sb.toString();
    }

    private static String av(Map<String, AttributeValue> item, String key) {
        AttributeValue val = item.get(key);
        if (val == null) return null;
        return val.s() != null ? val.s() : val.n();
    }

    private List<Map<String, AttributeValue>> alertRows() {
        // Use alertsById (enforces attribute_not_exists(alertId); no duplicates by id).
        return new ArrayList<>(ddb.alertsById.values());
    }

    private List<Map<String, AttributeValue>> historyRows() {
        List<Map<String, AttributeValue>> result = new ArrayList<>();
        for (Map<String, AttributeValue> item : ddb.putItems) {
            // dtc-history items have dtcId but no actionId (which only action-queue items carried)
            if (item.containsKey("dtcId") && !item.containsKey("actionId")) result.add(item);
        }
        return result;
    }

    private List<Map<String, AttributeValue>> pendingActionRows() {
        List<Map<String, AttributeValue>> result = new ArrayList<>();
        for (Map<String, AttributeValue> item : ddb.putItems) {
            if (item.containsKey("actionId")) result.add(item);
        }
        return result;
    }

    // ── Case 1: writes alert + history with correct fields ──────────────────────────────

    @Test
    public void handleUdsDtcEvent_writesAlertAndHistory() throws Exception {
        buildHandler(TRIPS_TABLE);
        ddb.seedCatalogEntry(DTC_CODE, EVENT_ID, SEVERITY_HINT);

        callFlatMap(udsDtcJson(VEHICLE_ID, TRIP_ID, DTC_CODE));

        List<Map<String, AttributeValue>> alerts  = alertRows();
        List<Map<String, AttributeValue>> history = historyRows();

        assertEquals("Exactly one maintenance-alert row", 1, alerts.size());
        assertEquals("Exactly one dtc-history row",       1, history.size());

        Map<String, AttributeValue> alert = alerts.get(0);
        assertEquals("source=fwe-uds-dtc",        "fwe-uds-dtc", av(alert, "source"));
        assertEquals("eventId matches catalog",    EVENT_ID,      av(alert, "eventId"));
        // alertType uses eventId for unified namespace with threshold path
        assertEquals("alertType=eventId (unified namespace)", EVENT_ID, av(alert, "alertType"));
        // dtcCode preserved as separate field for DTC-specific tooling
        assertEquals("dtcCode preserved",          DTC_CODE,      av(alert, "dtcCode"));
        assertEquals("severity mapped from P1→HIGH", "HIGH",      av(alert, "severity"));
        assertEquals("tripId present",             TRIP_ID,       av(alert, "tripId"));
        assertEquals("vehicleId correct",          VEHICLE_ID,    av(alert, "vehicleId"));

        Map<String, AttributeValue> hist = history.get(0);
        assertEquals("source=fwe-uds-dtc",  "fwe-uds-dtc", av(hist, "source"));
        assertEquals("code correct",         DTC_CODE,      av(hist, "code"));
        assertEquals("tripId on history",    TRIP_ID,       av(hist, "tripId"));
    }

    // ── Case 2: dedup within same trip ──────────────────────────────────────────────────

    @Test
    public void handleUdsDtcEvent_dedupsWithinTrip() throws Exception {
        buildHandler(TRIPS_TABLE);
        ddb.seedCatalogEntry(DTC_CODE, EVENT_ID, SEVERITY_HINT);

        String json = udsDtcJson(VEHICLE_ID, TRIP_ID, DTC_CODE);
        callFlatMap(json);
        callFlatMap(json);

        assertEquals("Exactly one alert despite two calls", 1, alertRows().size());
        assertEquals("Exactly one history row",             1, historyRows().size());
    }

    // ── Case 3: no dedup across different trips ──────────────────────────────────────────
    //
    // Two polls for the same code on the same vehicle but for different trips (T0 and T1+30s).
    // The first poll activates the DTC (CREATED). Between trips the DTC is cleared; the second
    // poll re-activates it (CREATED again, new alert). This verifies that the UDS path does
    // not share the threshold path's episode cache (catalogEpisodes; until issue
    // 2026-12-08-catalog-alert-once-per-car, a per-process-lifetime tripAlerts set).

    @Test
    public void handleUdsDtcEvent_noDedupAcrossTrips() throws Exception {
        buildHandler(TRIPS_TABLE);
        ddb.seedCatalogEntry(DTC_CODE, EVENT_ID, SEVERITY_HINT);

        // First trip at T0.
        callFlatMap(udsDtcJson(VEHICLE_ID, TRIP_ID, DTC_CODE));
        // Simulate a DTC clear between trips so the second poll is a fresh activation.
        // (In production each trip's DTC activation follows a clear; without the clear
        // the replay guard would classify the second same-ts poll as a duplicate report.)
        ddb.dtcHistoryByKey.clear();  // reset tracked rows so putNewRow sees a free key
        // Second trip at a later timestamp (T0+30s) — fresh activation after the clear.
        callFlatMap(udsDtcJsonAtTs(VEHICLE_ID, TRIP_ID_2, DTC_CODE, "1749067987000"));

        assertEquals("Two alerts — one per trip", 2, alertRows().size());
        assertEquals("Two history rows",          2, historyRows().size());
    }

    // ── Case 4: unknown code → no writes ────────────────────────────────────────────────

    @Test
    public void handleUdsDtcEvent_skipsUnknownCode() throws Exception {
        buildHandler(TRIPS_TABLE);
        // seed catalog with a DIFFERENT code so the lookup for P9999 finds nothing
        ddb.seedCatalogEntry(DTC_CODE, EVENT_ID, SEVERITY_HINT);

        callFlatMap(udsDtcJson(VEHICLE_ID, TRIP_ID, "P9999"));

        assertEquals("No alerts for unknown code",  0, alertRows().size());
        assertEquals("No history for unknown code", 0, historyRows().size());
    }

    // ── Case 5: resolves tripId from active-trips table ─────────────────────────────────

    @Test
    public void handleUdsDtcEvent_resolvesTripIdFromActiveTripsTable() throws Exception {
        buildHandler(TRIPS_TABLE);
        ddb.seedCatalogEntry(DTC_CODE, EVENT_ID, SEVERITY_HINT);
        ddb.seedActiveTrip(VEHICLE_ID, TRIP_ID); // trip table returns this for the scan

        // Record has no tripId field — must be resolved from table
        callFlatMap(udsDtcJson(VEHICLE_ID, null, DTC_CODE));

        List<Map<String, AttributeValue>> alerts = alertRows();
        assertEquals("One alert written", 1, alerts.size());
        assertEquals("tripId resolved from table", TRIP_ID, av(alerts.get(0), "tripId"));

        List<Map<String, AttributeValue>> history = historyRows();
        assertEquals("One history row", 1, history.size());
        assertEquals("tripId on history", TRIP_ID, av(history.get(0), "tripId"));
    }

    // ── Case 6: uds_dtc does NOT trigger the threshold path ─────────────────────────────

    @Test
    public void handleUdsDtcEvent_doesNotTriggerThresholdPath() throws Exception {
        buildHandler(TRIPS_TABLE);
        ddb.seedCatalogEntry(DTC_CODE, EVENT_ID, SEVERITY_HINT);

        callFlatMap(udsDtcJson(VEHICLE_ID, TRIP_ID, DTC_CODE));

        // Threshold-path alerts have status=OPEN and are written by storeMaintenanceAlert
        // which is reached through EventCatalogEvaluator. Those rows would have alertType
        // set to a threshold-based type (OIL_CHANGE_DUE, BRAKE_REPLACEMENT_CRITICAL, etc.)
        // NOT to DTC_CODE. We verify the only alert row present has source=fwe-uds-dtc,
        // meaning the threshold path did not fire.
        List<Map<String, AttributeValue>> alerts = alertRows();
        assertEquals("Exactly one alert (from uds-dtc path, not threshold)", 1, alerts.size());
        assertEquals("Alert source must be fwe-uds-dtc, not threshold path",
                "fwe-uds-dtc", av(alerts.get(0), "source"));
    }

    // ── Case 7: no UDS DTC writes a pending action ──────────────────────────────────
    //
    // CRITICAL/HIGH UDS DTCs used to write a PENDING row to the VFO action-queue table.
    // The writer and the table are retired (issue 2026-10-05-flink-vfo-action-queue-writer-removed),
    // so these cases assert that no such row is written.

    @Test
    public void handleUdsDtcEvent_writesNoPendingActionForHighSeverity() throws Exception {
        // The VFO action queue is retired (issue 2026-10-05-flink-vfo-action-queue-writer-removed):
        // a HIGH-severity UDS DTC writes its dtc-history and maintenance-alert rows and nothing else.
        buildHandler(TRIPS_TABLE);
        ddb.seedCatalogEntry(DTC_CODE, EVENT_ID, SEVERITY_HINT);

        callFlatMap(udsDtcJson(VEHICLE_ID, TRIP_ID, DTC_CODE));

        assertEquals("no pending-action row", 0, pendingActionRows().size());
    }

    @Test
    public void handleUdsDtcEvent_skipsPendingActionForLowSeverity() throws Exception {
        // P3 → LOW severity → no pending action
        buildHandler(TRIPS_TABLE);
        ddb.seedCatalogEntry(DTC_CODE, EVENT_ID, "P3");

        callFlatMap(udsDtcJson(VEHICLE_ID, TRIP_ID, DTC_CODE));

        // alert + history written, but no pending action
        assertEquals("alert written",   1, alertRows().size());
        assertEquals("history written", 1, historyRows().size());
        assertEquals("no pending action for LOW severity", 0, pendingActionRows().size());
    }

    // ── Case 9: cache cold-start retry on transient DDB failure ─────────────────────────
    //
    // Regression for security-review cycle 1 finding: prior implementation always
    // published the (possibly empty) cache map even when the catalog scan threw,
    // permanently disabling FWE-UDS DTC alerting until JVM restart on a single
    // transient DDB throttle. Fix: only publish the cache on successful scan; the
    // next call retries.

    @Test
    public void handleUdsDtcEvent_retriesCacheLoadAfterTransientFailure() throws Exception {
        buildHandler(TRIPS_TABLE);
        ddb.seedCatalogEntry(DTC_CODE, EVENT_ID, SEVERITY_HINT);

        // Use distinct timestamps between calls so the pre-existing
        // MaintenanceHandler.processedMessages JSON-hash dedup (above the uds_dtc branch)
        // doesn't suppress the second call. Production sees varied timestamps from each
        // FWE polling cycle (30s cadence), so different hashes are realistic.
        String firstJson  = udsDtcJsonAtTs(VEHICLE_ID, TRIP_ID, DTC_CODE, "1749067957000");
        String secondJson = udsDtcJsonAtTs(VEHICLE_ID, TRIP_ID, DTC_CODE, "1749067987000"); // +30s

        // First call: arm the catalog scan to throw (simulates transient DDB throttle
        // during cache cold-start). Catalog lookup fails → no event_id resolves → both
        // writes skipped (per the "skip + log on missing event_id" branch).
        ddb.throwNextCatalogScan = true;
        callFlatMap(firstJson);
        assertEquals("first call: no alert written (cache load failed)", 0, alertRows().size());
        assertEquals("first call: no history written",                   0, historyRows().size());

        // Second call: scan succeeds → cache populates → alert + history write.
        // The fix is verified by this success: if the first failure had poisoned the
        // cache (publishing an empty map), this second call would also skip writes.
        // Equally, if the per-trip dedup add ran BEFORE the catalog lookup, the
        // dedup set would block the retry — that bug was caught + fixed in the same
        // cycle by moving the dedup-add to after a successful catalog lookup.
        callFlatMap(secondJson);
        assertEquals("second call: alert written after retry succeeded", 1, alertRows().size());
        assertEquals("second call: history written after retry",         1, historyRows().size());
    }

    // ── Case 10: UPDATE preserves operator-owned fields (regression for 2026-08-05-dtc-id-unstable-across-polls) ──
    //
    // Scenario: an ACTIVE DTC row already exists in dtc-history. A second telemetry poll for
    // the same (vehicleId, code) fires. handleUdsDtcEvent mints a *new* UUID for dtcId on
    // every call and passes it via extraAttrs.  Before the fix, upsertActiveDtc's UPDATE
    // path merged every extraAttrs entry into the SET expression, clobbering dtcId,
    // relatedServiceId, and clearedDate on every poll.
    //
    // Assertions:
    //   A. The UpdateItemRequest expression does NOT name dtcId, relatedServiceId, or
    //      clearedDate — they are absent from expressionAttributeNames.
    //   B. occurrenceCount IS being incremented (":one" and "if_not_exists" present in
    //      the expression) — proves the UPDATE path actually executed; a test that passes
    //      because nothing ran would be worthless.
    //   C. relatedServiceId set by a prior operator action survives: seed a row with a
    //      non-empty relatedServiceId, drive one event, assert the UPDATE request does
    //      not carry relatedServiceId among its attribute-name placeholders.

    @Test
    public void upsertActiveDtc_preservesOperatorOwnedFieldsOnUpdate() throws Exception {
        buildHandler(TRIPS_TABLE);
        ddb.seedCatalogEntry(DTC_CODE, EVENT_ID, SEVERITY_HINT);

        // ── Seed an existing ACTIVE DTC row (simulates the first poll having written it) ──
        // The row carries:
        //   dtcId            = "first-id" (must survive the second poll)
        //   relatedServiceId = "svc-booking-42" (set by an operator via Schedule Service)
        //   occurrenceCount  = 1
        String originalDtcId = "first-id";
        String operatorServiceId = "svc-booking-42";
        Map<String, AttributeValue> existingRow = new HashMap<>();
        existingRow.put("vehicleId",       AttributeValue.builder().s(VEHICLE_ID).build());
        existingRow.put("timestamp",       AttributeValue.builder().n("1749067957000").build());
        existingRow.put("source",          AttributeValue.builder().s("fwe-uds-dtc").build());
        existingRow.put("status",          AttributeValue.builder().s("ACTIVE").build());
        existingRow.put("activeCode",      AttributeValue.builder().s(DTC_CODE).build());
        existingRow.put("dtcId",           AttributeValue.builder().s(originalDtcId).build());
        existingRow.put("relatedServiceId",AttributeValue.builder().s(operatorServiceId).build());
        existingRow.put("occurrenceCount", AttributeValue.builder().n("1").build());
        ddb.seedActiveDtcRow(existingRow);

        // ── Second poll: different timestamp → fresh UUID minted for dtcId in handleUdsDtcEvent ──
        // The second event has a later timestamp (+30s) so the JSON-hash dedup doesn't
        // suppress it. The new dtcId value in extraAttrs must NOT reach the UPDATE SET.
        // updateReturnAttributes simulates the ALL_OLD response DynamoDB returns.
        // alertedSeverity="HIGH" matches the incoming severity, so updateIfNewer returns
        // UPDATED rather than UPDATED_NEEDS_ALERT, and capturedUpdateRequests stays at 1
        // (no markAlertWritten call).
        ddb.updateReturnAttributes.put("alertedSeverity", AttributeValue.builder().s("HIGH").build());
        String secondPollJson = udsDtcJsonAtTs(VEHICLE_ID, TRIP_ID, DTC_CODE, "1749067987000");
        callFlatMap(secondPollJson);

        // ── Assertion A: update path executed (not put path) ──
        assertEquals("UPDATE path executed — no new PutItem for the second poll",
                0, ddb.putItems.stream()
                        .filter(i -> i.containsKey("dtcId") && !i.containsKey("actionId"))
                        .count());
        assertEquals("Exactly one UpdateItemRequest captured", 1, ddb.capturedUpdateRequests.size());

        UpdateItemRequest updateReq = ddb.capturedUpdateRequests.get(0);

        // ── Assertion B: occurrenceCount increment is present (proves the update ran) ──
        String expr = updateReq.updateExpression();
        assertTrue("occurrenceCount increment present in SET expression",
                expr != null && expr.contains("occurrenceCount"));
        assertTrue("if_not_exists present (atomic increment pattern)",
                expr != null && expr.contains("if_not_exists"));

        // ── Assertion C: operator-owned fields are NOT among the attribute-name placeholders ──
        // expressionAttributeNames maps #xtraN → actual field name.  If dtcId or
        // relatedServiceId appear as any value in that map, the fix is broken.
        Map<String, String> ean = updateReq.expressionAttributeNames();
        assertNotNull("expressionAttributeNames must be present", ean);
        assertFalse("dtcId must NOT be in UPDATE expression attribute names (row-identity field)",
                ean.containsValue("dtcId"));
        assertFalse("relatedServiceId must NOT be in UPDATE expression attribute names (operator-owned)",
                ean.containsValue("relatedServiceId"));
        assertFalse("clearedDate must NOT be in UPDATE expression attribute names (operator-owned)",
                ean.containsValue("clearedDate"));

        // ── Assertion D: PutItem path still applies all three fields on row creation ──
        // Clear the seeded active row so the next call takes the PutItem path.
        ddb.activeDtcRows.clear();
        ddb.capturedUpdateRequests.clear();
        ddb.putItems.clear();

        String thirdPollJson = udsDtcJsonAtTs(VEHICLE_ID, TRIP_ID, DTC_CODE, "1749068017000");
        callFlatMap(thirdPollJson);

        List<Map<String, AttributeValue>> newHistoryRows = historyRows();
        assertEquals("PutItem path taken when no active row exists", 1, newHistoryRows.size());
        assertNotNull("dtcId present in new row (PutItem path)",
                newHistoryRows.get(0).get("dtcId"));
        assertEquals("relatedServiceId present in new row (empty string from extraAttrs)",
                "", av(newHistoryRows.get(0), "relatedServiceId"));
        assertEquals("clearedDate present in new row (empty string from extraAttrs)",
                "", av(newHistoryRows.get(0), "clearedDate"));
    }

    // ── Case 11: no alert on repeated poll of already-active DTC (same severity) ──────────
    //
    // Core regression for issues/2026-10-06-uds-dtc-alert-per-poll.
    // When a DTC is already ACTIVE and a poll updates its lastSeenAt, raiseDtc returns UPDATED.
    // shouldWriteUdsAlert() returns false for UPDATED → writeMaintenanceAlertItem must NOT run.

    @Test
    public void handleUdsDtcEvent_noAlertOnUpdateOfActiveDtcWithSameSeverity() throws Exception {
        buildHandler(TRIPS_TABLE);
        ddb.seedCatalogEntry(DTC_CODE, EVENT_ID, SEVERITY_HINT); // P1 → HIGH

        // Seed an existing ACTIVE row so findLatestActiveRow takes the UPDATE path.
        Map<String, AttributeValue> existingRow = new HashMap<>();
        existingRow.put("vehicleId",       AttributeValue.builder().s(VEHICLE_ID).build());
        existingRow.put("timestamp",       AttributeValue.builder().n("1749067957000").build());
        existingRow.put("source",          AttributeValue.builder().s("fwe-uds-dtc").build());
        existingRow.put("status",          AttributeValue.builder().s("ACTIVE").build());
        existingRow.put("activeCode",      AttributeValue.builder().s(DTC_CODE).build());
        existingRow.put("severity",        AttributeValue.builder().s("HIGH").build());
        existingRow.put("lastSeenAt",      AttributeValue.builder().n("1749067957000").build());
        existingRow.put("occurrenceCount", AttributeValue.builder().n("1").build());
        ddb.seedActiveDtcRow(existingRow);
        // UpdateItem returns ALL_OLD with the stored severity "HIGH" and the alertedSeverity
        // marker matching ("HIGH" == "HIGH") — the realistic production state after a
        // successful first activation.  alertedSeverity == newSeverity → UPDATED →
        // shouldWriteUdsAlert() = false → no alert, no markAlertWritten call.
        //
        // Catches M-R1: if ALL_OLD is dropped, response is empty → alertedSeverity=null →
        // needsAlert=true → UPDATED_NEEDS_ALERT → alert → test fails (expected 0, got 1).
        // Catches new M-R2: if needsAlert were always true → alert → test fails.
        ddb.updateReturnAttributes.put("severity",        AttributeValue.builder().s("HIGH").build());
        ddb.updateReturnAttributes.put("alertedSeverity", AttributeValue.builder().s("HIGH").build());
        ddb.updateReturnAttributes.put("severity",     AttributeValue.builder().s("HIGH").build());
        ddb.updateReturnAttributes.put("alertWritten", AttributeValue.builder().s("1").build());

        // Different timestamp than the seeded row so the update condition (#lsa < :ts) passes.
        String pollJson = udsDtcJsonAtTs(VEHICLE_ID, TRIP_ID, DTC_CODE, "1749068017000");
        callFlatMap(pollJson);

        assertEquals("No maintenance-alert on UPDATED with same severity", 0, alertRows().size());
        assertEquals("UPDATE path was taken (not PUT)", 1, ddb.capturedUpdateRequests.size());
    }

    // ── Case 12: alert written when severity escalates while DTC is active ──────────────
    //
    // When the catalog changes the severity mapping for a code while the code is ACTIVE,
    // a new poll with a higher severity sees alertedSeverity != newSeverity → UPDATED_NEEDS_ALERT →
    // shouldWriteUdsAlert() = true → alert written with new id (vid|rowKey|code|CRITICAL).
    // CapturingDdb enforces attribute_not_exists(alertId), so a same-severity replay is deduped.
    // (Probe A — full GSI-correct escalation test — lives in MaintenanceProcessorReplayGuardTest.)

    @Test
    public void handleUdsDtcEvent_writesAlertOnSeverityChangeWhileActive() throws Exception {
        buildHandler(TRIPS_TABLE);
        // Catalog maps DTC_CODE to CRITICAL (P0) — higher than the existing row's "HIGH".
        ddb.seedCatalogEntry(DTC_CODE, EVENT_ID, "P0"); // P0 → CRITICAL

        // Seed an existing ACTIVE row whose stored severity is "HIGH".
        Map<String, AttributeValue> existingRow = new HashMap<>();
        existingRow.put("vehicleId",       AttributeValue.builder().s(VEHICLE_ID).build());
        existingRow.put("timestamp",       AttributeValue.builder().n("1749067957000").build());
        existingRow.put("source",          AttributeValue.builder().s("fwe-uds-dtc").build());
        existingRow.put("status",          AttributeValue.builder().s("ACTIVE").build());
        existingRow.put("activeCode",      AttributeValue.builder().s(DTC_CODE).build());
        existingRow.put("severity",        AttributeValue.builder().s("HIGH").build());
        existingRow.put("lastSeenAt",      AttributeValue.builder().n("1749067957000").build());
        existingRow.put("occurrenceCount", AttributeValue.builder().n("1").build());
        ddb.seedActiveDtcRow(existingRow);

        // ALL_OLD has severity="HIGH" but no alertedSeverity (null = not yet alerted at CRITICAL).
        // alertedSeverity (null) != newSeverity ("CRITICAL") → UPDATED_NEEDS_ALERT → alert.
        ddb.updateReturnAttributes.put("severity", AttributeValue.builder().s("HIGH").build());

        String pollJson = udsDtcJsonAtTs(VEHICLE_ID, TRIP_ID, DTC_CODE, "1749068017000");
        callFlatMap(pollJson);

        List<Map<String, AttributeValue>> alerts = alertRows();
        assertEquals("Alert written on severity escalation", 1, alerts.size());
        assertEquals("Alert carries new (CRITICAL) severity", "CRITICAL", av(alerts.get(0), "severity"));
        // 2 UpdateItemRequests: (1) updateIfNewer for the severity-change detection,
        // (2) markAlertWritten on the dtc-history row after the alert put succeeds.
        assertEquals("UPDATE path taken; alertedSeverity marker set after alert write", 2, ddb.capturedUpdateRequests.size());
    }

    // ── Case 13: alert still written on first activation (CREATED path still fires) ─────
    //
    // Regression guard: after the fix, CREATED must still write an alert.
    // Explicitly asserts shouldWriteUdsAlert() returns true for CREATED.

    @Test
    public void handleUdsDtcEvent_writesAlertOnFirstActivation_createdPathStillFires() throws Exception {
        buildHandler(TRIPS_TABLE);
        ddb.seedCatalogEntry(DTC_CODE, EVENT_ID, SEVERITY_HINT);
        // activeDtcRows is empty → findLatestActiveRow returns null → PUT path → CREATED

        callFlatMap(udsDtcJson(VEHICLE_ID, TRIP_ID, DTC_CODE));

        assertEquals("Alert written on first activation (CREATED)",    1, alertRows().size());
        assertEquals("History row written on first activation",         1, historyRows().size());
        // No updateIfNewer UpdateItem (PUT path taken); one UpdateItem for the alertedSeverity marker.
        assertEquals("One UpdateItemRequest — PUT path for dtcHistory, alertedSeverity marker set", 1, ddb.capturedUpdateRequests.size());
    }

}
