package com.cms.telemetry;

import org.apache.flink.util.Collector;
import org.junit.After;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.lang.reflect.Field;
import java.time.Instant;
import java.util.*;
import java.util.stream.Collectors;

import static com.cms.telemetry.FakeDtcDynamoDb.num;
import static com.cms.telemetry.FakeDtcDynamoDb.str;
import static org.junit.Assert.*;

/**
 * One catalog alert per episode, per car and alert type (CMS issue
 * 2026-12-08-catalog-alert-once-per-car). Before the fix MaintenanceProcessor kept a
 * vehicleId-alertType set that only a restart or 5,000 entries emptied: a repeat flat on the same
 * car raised nothing, and every restart alerted an open episode again.
 *
 * A rule with a dtc_code: the episode is the code's dtc-history activation row. A clear (Mark
 * cleared, remote clear) ends it; a restart does not re-alert it. A rule without one: the episode
 * ends when the car's readings stay clear for CATALOG_CLEAR_HOLD_MS of car time.
 *
 * A "restart" is a new MaintenanceHandler over the same {@link FakeDtcDynamoDb}.
 */
public class MaintenanceProcessorCatalogEpisodeTest {

    private static final String ALERTS_TABLE = "cms-test-storage-maintenance-alerts";
    private static final String TRIPS_TABLE  = "cms-test-storage-trips";
    private static final Collector<String> NO_OP = new Collector<String>() {
        @Override public void collect(String r) {}
        @Override public void close() {}
    };
    private static final long T0 = 1_790_513_600_000L;
    private static final long MIN = 60_000L;
    private static final long HOLD = MaintenanceProcessor.MaintenanceHandler.CATALOG_CLEAR_HOLD_MS;
    private static final long RECHECK = MaintenanceProcessor.MaintenanceHandler.CATALOG_RECHECK_MS;

    private FakeDtcDynamoDb ddb;
    /** Processing time every handler in a test reads. */
    private final long[] clock = {T0};

    @Before
    public void setUp() throws Exception {
        ddb = new FakeDtcDynamoDb();
        clearStaticCaches();
        ddb.catalog.add(rule("maintenance.flat_tire", "tire_pressure_fl", "<", "15", 4, "C2206"));
        ddb.catalog.add(rule("maintenance.washer_fluid_low", "washerFluidLevel", "<", "10", 1, null));
    }

    @After
    public void tearDown() throws Exception {
        clearStaticCaches();
        assertEquals("MaintenanceProcessor sent a request DynamoDB would reject", Collections.emptyList(), ddb.validationErrors);
    }

    // ── rules with a dtc_code: dtc-history holds the episode ─────────────────────

    /** Prompt 86's case: flat, the row and alert cleared by an operator, flat again. */
    @Test
    public void aRepeatFlatAfterAnOperatorClearRaisesASecondAlert() throws Exception {
        String vid = "VEH-EP-OPCLR";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        assertEquals("the first flat alerts", 1, flatAlerts(vid).size());

        clock[0] = T0 + MIN;
        ddb.operatorClear(vid, "C2206", Instant.ofEpochMilli(T0 + MIN));
        clock[0] = T0 + 2 * MIN;
        h.flatMap(flat(vid, T0 + 2 * MIN, 9.0), NO_OP);

        List<Map<String, AttributeValue>> alerts = flatAlerts(vid);
        assertEquals("the flat after the clear alerts again, in the same JVM", 2, alerts.size());
        List<Map<String, AttributeValue>> active = ddb.activeRowsWithCode(vid, "C2206");
        assertEquals("on a new activation row", 1, active.size());
        long newRow = num(active.get(0), "timestamp");
        assertEquals("keyed on processing time, as before", T0 + 2 * MIN, newRow);
        Set<String> ids = alerts.stream().map(a -> str(a.get("alertId"))).collect(Collectors.toSet());
        assertEquals(new HashSet<>(Arrays.asList(vid + "|" + T0 + "|C2206|CRITICAL", vid + "|" + newRow + "|C2206|CRITICAL")), ids);
        assertEquals("CRITICAL", str(active.get(0).get("alertedSeverity")));
    }

    /** A vehicle-command clear (CLEARED_REMOTE, numeric clearedAt) ends the episode the same way. */
    @Test
    public void aRepeatFlatAfterARemoteClearRaisesASecondAlert() throws Exception {
        String vid = "VEH-EP-RMCLR";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        ddb.remoteClear(vid, "C2206", Instant.ofEpochMilli(T0 + MIN));
        clock[0] = T0 + 2 * MIN;
        h.flatMap(flat(vid, T0 + 2 * MIN, 9.0), NO_OP);
        assertEquals(2, flatAlerts(vid).size());
    }

    /**
     * Within CATALOG_RECHECK_MS of the last check the cache answers alone; the clear is noticed at
     * the first triggering report after it.
     */
    @Test
    public void aClearIsNoticedAtTheFirstReportAfterTheRecheckInterval() throws Exception {
        String vid = "VEH-EP-RECHECK";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        ddb.operatorClear(vid, "C2206", Instant.ofEpochMilli(T0 + 1_000L));
        int updatesBefore = ddb.dtcUpdates.size(), putsBefore = ddb.dtcPutAttempts.size();
        clock[0] = T0 + RECHECK - 1;
        h.flatMap(flat(vid, T0 + RECHECK - 1, 10.0), NO_OP);
        assertEquals("inside the interval: no alert", 1, flatAlerts(vid).size());
        assertEquals("and no DynamoDB write", updatesBefore, ddb.dtcUpdates.size());
        assertEquals(putsBefore, ddb.dtcPutAttempts.size());
        clock[0] = T0 + RECHECK;
        h.flatMap(flat(vid, T0 + RECHECK, 10.0), NO_OP);
        assertEquals("at the interval: the clear is seen and the flat alerts", 2, flatAlerts(vid).size());
    }

    /**
     * A raise the replay guard skips is not remembered: a replayed report older than the clear,
     * then a real one seconds later, and the real one alerts at once.
     */
    @Test
    public void aSkippedReplayDoesNotHoldBackTheNextRealReport() throws Exception {
        String vid = "VEH-EP-SKIP";
        handler().flatMap(flat(vid, T0, 10.5), NO_OP);
        ddb.operatorClear(vid, "C2206", Instant.ofEpochMilli(T0 + 2 * MIN));
        MaintenanceProcessor.MaintenanceHandler restarted = handler();
        String replay = flat(vid, T0 + MIN, 10.5);
        clock[0] = T0 + 3 * MIN;
        restarted.flatMap(replay, NO_OP);
        assertEquals("the replay is fenced by the clear", 0, ddb.activeRowsWithCode(vid, "C2206").size());
        assertEquals(1, flatAlerts(vid).size());
        restarted.flatMap(flat(vid, T0 + 3 * MIN + 5_000L, 9.0), NO_OP);
        assertEquals("the real report five seconds later alerts", 2, flatAlerts(vid).size());
    }

    /** A flat that never clears, over ten minutes of reports in one JVM: one alert, the row kept fresh. */
    @Test
    public void aFlatThatStaysWritesOneAlertAndKeepsTheRowFresh() throws Exception {
        String vid = "VEH-EP-STAYS";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        for (long t = T0; t <= T0 + 10 * MIN; t += 10_000L) {
            clock[0] = t;
            h.flatMap(flat(vid, t, 10.5), NO_OP);
        }
        assertEquals("one alert for the whole episode", 1, flatAlerts(vid).size());
        assertEquals("and one alert write: an alerted activation is not written again", 1, ddb.alertPutAttempts.size());
        List<Map<String, AttributeValue>> active = ddb.activeRowsWithCode(vid, "C2206");
        assertEquals(1, active.size());
        assertEquals("rechecks moved lastSeenAt", T0 + 10 * MIN, num(active.get(0), "lastSeenAt"));
        assertEquals("the activation is marked alerted", "CRITICAL", str(active.get(0).get("alertedSeverity")));
    }

    /** The restart half of the no-duplicate guard: an open episode is not alerted again. */
    @Test
    public void aRestartWithTheFlatStillOpenWritesNoSecondAlert() throws Exception {
        String vid = "VEH-EP-RESTART";
        handler().flatMap(flat(vid, T0, 10.5), NO_OP);
        for (int restart = 1; restart <= 3; restart++) {
            clock[0] = T0 + restart * MIN;
            handler().flatMap(flat(vid, T0 + restart * MIN, 10.5), NO_OP);
        }
        assertEquals("three restarts, one alert", 1, flatAlerts(vid).size());
        assertEquals("and one alert write", 1, ddb.alertPutAttempts.size());
        assertEquals(1, ddb.activeRowsWithCode(vid, "C2206").size());
    }

    /**
     * The marker write failed, so the activation reads UPDATED_NEEDS_ALERT after a restart; the
     * deterministic alertId's conditional put keeps the retry from writing a second alert, and the
     * retry lands the marker.
     */
    @Test
    public void aLostMarkerIsRepairedWithoutASecondAlert() throws Exception {
        String vid = "VEH-EP-MARKER";
        ddb.failDtcUpdates = 1;   // the first flat's only UpdateItem is the marker
        handler().flatMap(flat(vid, T0, 10.5), NO_OP);
        assertEquals(1, flatAlerts(vid).size());
        assertNull("the marker write failed", ddb.activeRowsWithCode(vid, "C2206").get(0).get("alertedSeverity"));
        // An operator has already scheduled the repair; the retry must not overwrite the alert.
        Map<String, AttributeValue> first = flatAlerts(vid).get(0);
        first.put("status", s("SCHEDULED"));

        clock[0] = T0 + MIN;
        handler().flatMap(flat(vid, T0 + MIN, 10.5), NO_OP);
        assertEquals("the retry wrote no second alert", 1, flatAlerts(vid).size());
        assertEquals("and did not overwrite the first", "SCHEDULED", str(flatAlerts(vid).get(0).get("status")));
        assertEquals("and landed the marker", "CRITICAL",
                str(ddb.activeRowsWithCode(vid, "C2206").get(0).get("alertedSeverity")));
    }

    /**
     * Review cycle 1 W1: an alert put that fails (throttle, 5xx) is not counted as written. The
     * activation is not marked, and the next check writes the alert under the activation's id.
     */
    @Test
    public void aFailedAlertPutIsRetriedAtTheNextCheck() throws Exception {
        String vid = "VEH-EP-PUTFAIL";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        ddb.failAlertPuts = 1;
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        assertEquals("the put failed: no alert", 0, flatAlerts(vid).size());
        assertNull("and no marker", ddb.activeRowsWithCode(vid, "C2206").get(0).get("alertedSeverity"));
        h.flatMap(flat(vid, T0 + RECHECK, 10.5), NO_OP);
        List<Map<String, AttributeValue>> alerts = flatAlerts(vid);
        assertEquals("the next check writes it", 1, alerts.size());
        assertEquals(vid + "|" + T0 + "|C2206|CRITICAL", str(alerts.get(0).get("alertId")));
        assertEquals("CRITICAL", str(ddb.activeRowsWithCode(vid, "C2206").get(0).get("alertedSeverity")));
    }

    /**
     * Review cycle 1 S2: a raise whose row write fails (FAILED) still alerts (fail open), under the
     * report time, so two FAILED raises at different times are two alerts, not one id.
     */
    @Test
    public void failedRaisesAlertUnderTheirReportTimes() throws Exception {
        String vid = "VEH-EP-FAILED";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        ddb.failDtcPuts = 2;
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        h.flatMap(flat(vid, T0 + RECHECK, 10.5), NO_OP);
        Set<String> ids = flatAlerts(vid).stream().map(a -> str(a.get("alertId"))).collect(Collectors.toSet());
        assertEquals(new HashSet<>(Arrays.asList(vid + "|" + T0 + "|C2206|CRITICAL",
                vid + "|" + (T0 + RECHECK) + "|C2206|CRITICAL")), ids);
        assertEquals("no row was written", 0, ddb.rows(vid).size());
        assertEquals("and no marker write aimed at a row that doesn't exist (security review SS1)",
                Collections.emptyList(), ddb.dtcUpdates);
    }

    /**
     * A code CMS assigns from a catalog rule clears itself when the rule's readings stay normal for
     * CATALOG_CLEAR_HOLD_MS of car time (user, 2026-12-08): the row reads CLEARED with the reason, and
     * the next fault alerts again on a new row.
     */
    @Test
    public void aCatalogCodeAutoClearsAfterTheHoldAndTheNextFaultAlerts() throws Exception {
        String vid = "VEH-EP-AUTO";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        long c = T0 + MIN;
        h.flatMap(flat(vid, c, 34.0), NO_OP);
        h.flatMap(flat(vid, c + HOLD - 1, 34.0), NO_OP);
        assertEquals("normal for less than the hold: still ACTIVE", 1, ddb.activeRowsWithCode(vid, "C2206").size());

        h.flatMap(flat(vid, c + HOLD, 34.0), NO_OP);
        assertEquals("normal for the hold: cleared", 0, ddb.activeRowsWithCode(vid, "C2206").size());
        Map<String, AttributeValue> row = ddb.partition(vid).get(T0);
        assertEquals("CLEARED", str(row.get("status")));
        assertNull("out of the active-code index", row.get("activeCode"));
        assertEquals(c + HOLD, num(row, "clearedAt"));
        assertEquals(Instant.ofEpochMilli(c + HOLD).toString(), str(row.get("clearedDate")));
        assertEquals("flink-maintenance-processor", str(row.get("clearedBy")));
        assertEquals("auto-cleared: readings recovered", str(row.get("clearedAttestation").m().get("text")));

        h.flatMap(flat(vid, c + HOLD + MIN, 9.0), NO_OP);
        assertEquals("the next flat alerts again", 2, flatAlerts(vid).size());
        assertEquals("on a new row", 1, ddb.activeRowsWithCode(vid, "C2206").size());
    }

    /** A flat reading inside the hold starts it over; the code clears a full hold after it. */
    @Test
    public void aFaultReadingInsideTheHoldStartsItOver() throws Exception {
        String vid = "VEH-EP-AUTO-RESET";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        h.flatMap(flat(vid, T0 + MIN, 34.0), NO_OP);
        h.flatMap(flat(vid, T0 + 3 * MIN, 10.0), NO_OP);            // flat again inside the hold
        h.flatMap(flat(vid, T0 + 4 * MIN, 34.0), NO_OP);
        h.flatMap(flat(vid, T0 + MIN + HOLD, 34.0), NO_OP);         // a hold after the first normal reading
        assertEquals("the hold started over", 1, ddb.activeRowsWithCode(vid, "C2206").size());
        h.flatMap(flat(vid, T0 + 4 * MIN + HOLD, 34.0), NO_OP);
        assertEquals("a full hold after the last flat: cleared", 0, ddb.activeRowsWithCode(vid, "C2206").size());
        assertEquals(1, flatAlerts(vid).size());
    }

    /** After a restart the open row is read back, so recovered readings still clear it. */
    @Test
    public void aRestartedProcessorStillAutoClearsAnOpenCatalogCode() throws Exception {
        String vid = "VEH-EP-AUTO-RESTART";
        handler().flatMap(flat(vid, T0, 10.5), NO_OP);
        MaintenanceProcessor.MaintenanceHandler r = handler();
        r.flatMap(flat(vid, T0 + MIN, 34.0), NO_OP);
        r.flatMap(flat(vid, T0 + MIN + HOLD, 34.0), NO_OP);
        assertEquals(0, ddb.activeRowsWithCode(vid, "C2206").size());
        assertEquals("auto-cleared: readings recovered",
                str(ddb.partition(vid).get(T0).get("clearedAttestation").m().get("text")));
    }

    /**
     * Codes the car reports (UDS, OEM1, SOVD rows) keep today's rule: only Mark cleared or a remote
     * clear ends them. Normal catalog readings for the same code clear only CMS's own row.
     */
    @Test
    public void codesTheCarReportsStayActiveWhenReadingsRecover() throws Exception {
        String carOnly = "VEH-EP-CAR";
        ddb.partition(carOnly).put(T0, carRow(carOnly, T0, "fwe-uds-dtc"));
        MaintenanceProcessor.MaintenanceHandler h = handler();
        for (long t = T0 + MIN; t <= T0 + MIN + 2 * HOLD; t += MIN) h.flatMap(flat(carOnly, t, 34.0), NO_OP);
        assertEquals("the car's row stays ACTIVE", 1, ddb.activeRowsWithCode(carOnly, "C2206").size());
        assertEquals("and is not written", Collections.emptyList(), ddb.dtcUpdates);

        String both = "VEH-EP-BOTH";
        h.flatMap(flat(both, T0, 10.5), NO_OP);                     // CMS's row, key T0
        ddb.partition(both).put(T0 + 1, carRow(both, T0 + 1, "fwe-uds-dtc"));
        h.flatMap(flat(both, T0 + MIN, 34.0), NO_OP);
        h.flatMap(flat(both, T0 + MIN + HOLD, 34.0), NO_OP);
        List<Map<String, AttributeValue>> active = ddb.activeRowsWithCode(both, "C2206");
        assertEquals("only the car's row is left", 1, active.size());
        assertEquals("fwe-uds-dtc", str(active.get(0).get("source")));
        assertEquals("CLEARED", str(ddb.partition(both).get(T0).get("status")));
    }

    /** A report written after the clear run began (another writer) keeps the row open. */
    @Test
    public void aRowReportedDuringTheHoldIsNotAutoCleared() throws Exception {
        String vid = "VEH-EP-AUTO-RACE";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        h.flatMap(flat(vid, T0 + MIN, 34.0), NO_OP);
        ddb.partition(vid).get(T0).put("lastSeenAt", AttributeValue.builder().n(String.valueOf(T0 + 2 * MIN)).build());
        h.flatMap(flat(vid, T0 + MIN + HOLD, 34.0), NO_OP);
        assertEquals(1, ddb.activeRowsWithCode(vid, "C2206").size());
    }

    // Review cycle 1 of the auto-clear (review/review-autoclear-cycle1.md): the reviewer's probes P1, P3-P6.

    /** W1: a late, older flat arriving when a recheck is due does not restart the hold. */
    @Test
    public void anOlderFaultReadingWithARecheckDueDoesNotRestartTheHold() throws Exception {
        String vid = "VEH-EP-P1";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        h.flatMap(flat(vid, T0 + MIN, 34.0), NO_OP);
        String late = flat(vid, T0 + 30_000L, 10.0);
        clock[0] = T0 + 2 * MIN;
        h.flatMap(late, NO_OP);
        h.flatMap(flat(vid, T0 + MIN + HOLD, 34.0), NO_OP);
        assertEquals("a hold after T0+MIN clears", 0, ddb.activeRowsWithCode(vid, "C2206").size());
    }

    /** W2/R2: hydration is one active-code-index Query per car per processor lifetime. */
    @Test
    public void hydrationIsOneQueryPerCar() throws Exception {
        MaintenanceProcessor.MaintenanceHandler h = handler();
        for (long t = T0; t <= T0 + 20 * MIN; t += MIN) {
            h.flatMap(flat("VEH-EP-P3A", t, 34.0), NO_OP);
            h.flatMap(flat("VEH-EP-P3B", t + 1, 34.0), NO_OP);
        }
        long hydrations = ddb.gsiQueries.stream()
                .filter(q -> "vehicleId = :v".equals(q.keyConditionExpression())).count();
        assertEquals(2, hydrations);
    }

    /** After an auto-clear, a replayed flat older than the clear is fenced (restart). */
    @Test
    public void aReplayedOlderFlatAfterAnAutoClearIsFenced() throws Exception {
        String vid = "VEH-EP-P4";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        h.flatMap(flat(vid, T0 + MIN, 34.0), NO_OP);
        h.flatMap(flat(vid, T0 + MIN + HOLD, 34.0), NO_OP);
        assertEquals(0, ddb.activeRowsWithCode(vid, "C2206").size());
        MaintenanceProcessor.MaintenanceHandler r = handler();
        String replay = flat(vid, T0 + 30_000L, 10.0);
        clock[0] = T0 + MIN + HOLD + MIN;
        r.flatMap(replay, NO_OP);
        assertEquals("fenced: no new row", 0, ddb.activeRowsWithCode(vid, "C2206").size());
        assertEquals("fenced: no second alert", 1, flatAlerts(vid).size());
    }

    /** W2/R1: after a restart the trigger time is the row's lastSeenAt; older normal readings say nothing. */
    @Test
    public void afterARestartNormalReadingsOlderThanLastSeenAtSayNothing() throws Exception {
        String vid = "VEH-EP-P5";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        h.flatMap(flat(vid, T0 + 3 * MIN, 10.0), NO_OP);           // recheck: lastSeenAt T0+3min
        MaintenanceProcessor.MaintenanceHandler r = handler();
        String old = flat(vid, T0 + MIN, 34.0);
        clock[0] = T0 + 4 * MIN;
        r.flatMap(old, NO_OP);
        for (long t = T0 + 4 * MIN; t <= T0 + 4 * MIN + 2 * HOLD; t += MIN) r.flatMap(flat(vid, t, 34.0), NO_OP);
        assertEquals(0, ddb.activeRowsWithCode(vid, "C2206").size());
        assertEquals("cleared a hold after T0+4min, not earlier", T0 + 4 * MIN + HOLD, num(ddb.partition(vid).get(T0), "clearedAt"));
    }

    /** W2/R3: a row Mark-cleared during the hold costs one conditional update, not one per reading. */
    @Test
    public void aRowClearedElsewhereIsTriedOnce() throws Exception {
        String vid = "VEH-EP-P6";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        h.flatMap(flat(vid, T0 + MIN, 34.0), NO_OP);
        ddb.operatorClear(vid, "C2206", Instant.ofEpochMilli(T0 + 2 * MIN));
        for (long t = T0 + MIN + HOLD; t <= T0 + MIN + 3 * HOLD; t += MIN) h.flatMap(flat(vid, t, 34.0), NO_OP);
        long autoClears = ddb.dtcUpdates.stream()
                .filter(u -> u.updateExpression().contains("clearedAttestation")).count();
        assertEquals(1, autoClears);
        assertEquals("the operator's clear stands", "operator@example.com", str(ddb.partition(vid).get(T0).get("clearedBy")));
    }

    /**
     * Security review SW1: a car clock running ahead (up to the 5 min cap) must not put the clear
     * time in the future, where it would fence the car's own next reports of the code.
     */
    @Test
    public void theClearTimeIsNeverLaterThanProcessingTime() throws Exception {
        String vid = "VEH-EP-AHEAD";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        h.flatMap(flat(vid, T0 + MIN, 34.0), NO_OP);
        String ahead = flat(vid, T0 + MIN + HOLD, 34.0);
        clock[0] = T0 + MIN + HOLD - 4 * MIN;                      // the car's clock is 4 min ahead
        h.flatMap(ahead, NO_OP);
        Map<String, AttributeValue> row = ddb.partition(vid).get(T0);
        assertEquals("CLEARED", str(row.get("status")));
        assertEquals("processing time, not the car's", T0 + MIN + HOLD - 4 * MIN, num(row, "clearedAt"));
        assertEquals(Instant.ofEpochMilli(T0 + MIN + HOLD - 4 * MIN).toString(), str(row.get("clearedDate")));
        h.flatMap(flat(vid, T0 + MIN + HOLD - 3 * MIN, 9.0), NO_OP); // a real flat a minute later
        assertEquals("is not fenced: it alerts", 2, flatAlerts(vid).size());
    }

    // ── an auto-clear completes the code's open alerts (user, 2026-12-08; main_api dtc_clear.py rule) ──

    @Test
    public void anAutoClearCompletesTheCodesOpenAlertsAndNothingElse() throws Exception {
        String vid = "VEH-EP-COMPLETE";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        String own = str(flatAlerts(vid).get(0).get("alertId"));
        assertEquals("catalog alerts carry their code", "C2206", str(ddb.alerts.get(own).get("dtcCode")));
        long clearAt = T0 + MIN + HOLD;
        ddb.alerts.put("sched", alert("sched", vid, "C2206", "SCHEDULED", T0 + 10_000L));
        ddb.alerts.put("inprog", alert("inprog", vid, "C2206", "IN_PROGRESS", T0 + 20_000L));
        ddb.alerts.put("done", alert("done", vid, "C2206", "COMPLETED", T0 + 30_000L));
        ddb.alerts.put("other-code", alert("other-code", vid, "P0217", "OPEN", T0 + 40_000L));
        ddb.alerts.put("other-car", alert("other-car", "VEH-EP-ELSE", "C2206", "OPEN", T0 + 50_000L));
        ddb.alerts.put("after", alert("after", vid, "C2206", "OPEN", clearAt + 1));
        ddb.alerts.put("at", alert("at", vid, "C2206", "OPEN", clearAt));   // at the clear: completed
        Map<String, AttributeValue> noCode = alert("no-code", vid, null, "OPEN", T0 + 60_000L);
        ddb.alerts.put("no-code", noCode);

        h.flatMap(flat(vid, T0 + MIN, 34.0), NO_OP);
        h.flatMap(flat(vid, clearAt, 34.0), NO_OP);
        assertEquals("CLEARED", str(ddb.partition(vid).get(T0).get("status")));
        for (String id : new String[]{own, "sched", "inprog", "at"}) {
            assertEquals(id + " completed", "COMPLETED", str(ddb.alerts.get(id).get("status")));
            assertNotNull(id + " stamped", ddb.alerts.get(id).get("updatedAt"));
        }
        assertNull("an already COMPLETED alert is not written", ddb.alerts.get("done").get("updatedAt"));
        assertEquals("another code stays OPEN", "OPEN", str(ddb.alerts.get("other-code").get("status")));
        assertEquals("another car stays OPEN", "OPEN", str(ddb.alerts.get("other-car").get("status")));
        assertEquals("an alert raised after the clear stays OPEN", "OPEN", str(ddb.alerts.get("after").get("status")));
        assertEquals("an alert without dtcCode is outside the rule", "OPEN", str(ddb.alerts.get("no-code").get("status")));
        assertEquals("one write per completed alert", 4, ddb.alertUpdates.size());
    }

    /**
     * Review C1: while a row the car reports of the same code stays ACTIVE, the auto-clear clears only
     * CMS's row and leaves every alert of the code OPEN (Mark cleared clears all rows first).
     */
    @Test
    public void alertsStayOpenWhileTheCarStillReportsTheCode() throws Exception {
        String vid = "VEH-EP-CARALERT";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        ddb.partition(vid).put(T0 + 1, carRow(vid, T0 + 1, "fwe-uds-dtc"));
        ddb.alerts.put("uds", alert("uds", vid, "C2206", "OPEN", T0 + 1));
        h.flatMap(flat(vid, T0 + MIN, 34.0), NO_OP);
        h.flatMap(flat(vid, T0 + MIN + HOLD, 34.0), NO_OP);
        assertEquals("CMS's row cleared", "CLEARED", str(ddb.partition(vid).get(T0).get("status")));
        assertEquals("the car's row stays ACTIVE", "ACTIVE", str(ddb.partition(vid).get(T0 + 1).get("status")));
        assertEquals("its alert stays OPEN", "OPEN", str(ddb.alerts.get("uds").get("status")));
        assertEquals("and the catalog alert too", "OPEN", str(flatAlerts(vid).stream()
                .filter(a -> !"uds".equals(str(a.get("alertId")))).findFirst().get().get("status")));
        assertEquals("no alert written", 0, ddb.alertUpdates.size());
    }

    /** Review W3: an alert changed after the read (an operator moved it) is not rewritten. */
    @Test
    public void anAlertChangedAfterTheReadIsLeftAlone() throws Exception {
        String vid = "VEH-EP-RACE2";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        String own = str(flatAlerts(vid).get(0).get("alertId"));
        ddb.beforeNextAlertUpdate = () -> {
            ddb.alerts.get(own).put("status", s("IN_PROGRESS"));
            ddb.alerts.get(own).put("updatedAt", s("operator"));
        };
        h.flatMap(flat(vid, T0 + MIN, 34.0), NO_OP);
        h.flatMap(flat(vid, T0 + MIN + HOLD, 34.0), NO_OP);
        assertEquals("IN_PROGRESS", str(ddb.alerts.get(own).get("status")));
        assertEquals("operator", str(ddb.alerts.get(own).get("updatedAt")));
    }

    /** Every page of the index is read. */
    @Test
    public void anAutoClearCompletesAlertsOnEveryPage() throws Exception {
        String vid = "VEH-EP-PAGES";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(flat(vid, T0, 10.5), NO_OP);
        for (int i = 0; i < 3; i++) ddb.alerts.put("p" + i, alert("p" + i, vid, "C2206", "OPEN", T0 + 1_000L * (i + 1)));
        ddb.alertPageSize = 1;
        h.flatMap(flat(vid, T0 + MIN, 34.0), NO_OP);
        h.flatMap(flat(vid, T0 + MIN + HOLD, 34.0), NO_OP);
        for (int i = 0; i < 3; i++) assertEquals("COMPLETED", str(ddb.alerts.get("p" + i).get("status")));
        assertTrue("paged", ddb.alertQueries.size() >= 4);
    }

    /** An alert read or write that fails never fails or repeats the clear. */
    @Test
    public void anAlertFailureNeverFailsTheClear() throws Exception {
        String readFails = "VEH-EP-ALERTREAD";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(flat(readFails, T0, 10.5), NO_OP);
        ddb.failAlertQueries = 1;
        for (long t = T0 + MIN; t <= T0 + MIN + 2 * HOLD; t += MIN) h.flatMap(flat(readFails, t, 34.0), NO_OP);
        assertEquals("the clear stands", "CLEARED", str(ddb.partition(readFails).get(T0).get("status")));
        assertEquals("the alert stays OPEN", "OPEN", str(flatAlerts(readFails).get(0).get("status")));

        String writeFails = "VEH-EP-ALERTWRITE";
        h.flatMap(flat(writeFails, T0, 10.5), NO_OP);
        ddb.alerts.put("w2", alert("w2", writeFails, "C2206", "OPEN", T0 + 1_000L));
        ddb.failAlertUpdates = 1;
        for (long t = T0 + MIN; t <= T0 + MIN + 2 * HOLD; t += MIN) h.flatMap(flat(writeFails, t, 34.0), NO_OP);
        assertEquals("CLEARED", str(ddb.partition(writeFails).get(T0).get("status")));
        long open = alertsOf(writeFails, "maintenance.flat_tire").stream().filter(a -> "OPEN".equals(str(a.get("status")))).count()
                + ("OPEN".equals(str(ddb.alerts.get("w2").get("status"))) ? 1 : 0);
        assertEquals("one write failed, the other alert completed", 1, open);
        long autoClears = ddb.dtcUpdates.stream().filter(u -> u.updateExpression().contains("clearedAttestation")).count();
        assertEquals("each car's clear was written once", 2, autoClears);
    }

    // ── a rule without a dtc_code: readings end the episode ──────────────────────

    @Test
    public void aNoDtcAlertRaisesAgainOnlyAfterItsReadingStaysClearForTheHold() throws Exception {
        String vid = "VEH-EP-WASHER";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(washer(vid, T0, 5), NO_OP);
        h.flatMap(washer(vid, T0 + MIN, 4), NO_OP);
        assertEquals("open: one alert", 1, washerAlerts(vid).size());

        h.flatMap(washer(vid, T0 + 2 * MIN, 50), NO_OP);
        h.flatMap(washer(vid, T0 + 2 * MIN + HOLD - 1, 50), NO_OP);
        h.flatMap(washer(vid, T0 + 2 * MIN + HOLD, 5), NO_OP);
        assertEquals("clear for less than the hold: still the same episode", 1, washerAlerts(vid).size());

        // The trigger above started the hold over: clear readings from before it don't count.
        h.flatMap(washer(vid, T0 + 3 * MIN + HOLD, 50), NO_OP);
        h.flatMap(washer(vid, T0 + 3 * MIN + 2 * HOLD - 1, 50), NO_OP);
        h.flatMap(washer(vid, T0 + 3 * MIN + 2 * HOLD - 1 + 1_000L, 5), NO_OP);
        assertEquals("the hold restarted at the trigger", 1, washerAlerts(vid).size());

        long c = T0 + 4 * MIN + 2 * HOLD;
        h.flatMap(washer(vid, c, 50), NO_OP);
        h.flatMap(washer(vid, c + HOLD, 50), NO_OP);
        h.flatMap(washer(vid, c + HOLD + MIN, 5), NO_OP);
        assertEquals("clear for the hold: the next low alerts", 2, washerAlerts(vid).size());
        assertEquals("no dtc-history row for a rule without a code", 0, ddb.rows(vid).size());
    }

    /** A clear reading stamped before the last trigger (store and forward) says nothing about now. */
    @Test
    public void clearReadingsOlderThanTheLastTriggerDoNotCount() throws Exception {
        String vid = "VEH-EP-OLDCLR";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(washer(vid, T0 + 2 * HOLD, 5), NO_OP);
        h.flatMap(washer(vid, T0, 50), NO_OP);
        h.flatMap(washer(vid, T0 + HOLD, 50), NO_OP);
        h.flatMap(washer(vid, T0 + 2 * HOLD - 1, 50), NO_OP);
        h.flatMap(washer(vid, T0 + 2 * HOLD + 1_000L, 5), NO_OP);
        assertEquals(1, washerAlerts(vid).size());
    }

    /** Readings without the rule's field end nothing, however long they run. */
    @Test
    public void readingsWithoutTheFieldDoNotEndAnEpisode() throws Exception {
        String vid = "VEH-EP-NOFIELD";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(washer(vid, T0, 5), NO_OP);
        h.flatMap(flat(vid, T0 + MIN, 34.0), NO_OP);
        h.flatMap(flat(vid, T0 + MIN + 2 * HOLD, 34.0), NO_OP);
        h.flatMap(washer(vid, T0 + 3 * HOLD, 5), NO_OP);
        assertEquals(1, washerAlerts(vid).size());
    }

    /** Episodes are per car: one car's clear readings don't end another car's episode. */
    @Test
    public void anotherCarsClearReadingsDoNotEndAnEpisode() throws Exception {
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(washer("VEH-EP-A", T0, 5), NO_OP);
        h.flatMap(washer("VEH-EP-B", T0 + MIN, 50), NO_OP);
        h.flatMap(washer("VEH-EP-B", T0 + MIN + HOLD, 50), NO_OP);
        h.flatMap(washer("VEH-EP-A", T0 + 2 * MIN + HOLD, 5), NO_OP);
        assertEquals(1, washerAlerts("VEH-EP-A").size());
    }

    /**
     * Review cycle 1 S1: a triggering reading older than the newest trigger (store and forward)
     * neither moves the trigger time back nor restarts a hold that began after it.
     */
    @Test
    public void anOlderTriggerSaysNothing() throws Exception {
        String vid = "VEH-EP-OLDTRIG";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(washer(vid, T0 + 10_000L, 5), NO_OP);
        h.flatMap(washer(vid, T0 + 5_000L, 4), NO_OP);    // late, older trigger
        h.flatMap(washer(vid, T0 + 7_000L, 50), NO_OP);   // late clear, older than the trigger at +10 s
        h.flatMap(washer(vid, T0 + 7_000L + HOLD, 50), NO_OP);
        h.flatMap(washer(vid, T0 + 7_000L + HOLD + 1_000L, 5), NO_OP);
        assertEquals("the clear at +7 s did not count", 1, washerAlerts(vid).size());

        String v2 = "VEH-EP-OLDTRIG2";
        h.flatMap(washer(v2, T0, 5), NO_OP);
        h.flatMap(washer(v2, T0 + MIN, 50), NO_OP);
        h.flatMap(washer(v2, T0 + 30_000L, 4), NO_OP);    // late trigger, before the clear run began
        h.flatMap(washer(v2, T0 + MIN + HOLD, 50), NO_OP);
        h.flatMap(washer(v2, T0 + MIN + HOLD + 1_000L, 5), NO_OP);
        assertEquals("the late trigger did not restart the hold", 2, washerAlerts(v2).size());
    }

    /** Review cycle 1 S3: another car's new episode does not evict this one. */
    @Test
    public void anotherCarsNewEpisodeDoesNotEvictThisOne() throws Exception {
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(washer("VEH-EP-C", T0, 5), NO_OP);
        h.flatMap(washer("VEH-EP-D", T0 + 1_000L, 5), NO_OP);
        h.flatMap(washer("VEH-EP-C", T0 + 2_000L, 5), NO_OP);
        assertEquals(1, washerAlerts("VEH-EP-C").size());
    }

    // ── EventCatalogEvaluator clearOut ───────────────────────────────────────────

    @Test
    public void evaluatorReportsClearOnlyForRulesItRead() {
        EventCatalogEvaluator ev = new EventCatalogEvaluator("cms-test-event-catalog", "maintenance");
        Set<String> clear = new HashSet<>();
        ev.evaluate("{\"vehicleId\":\"V\",\"timestamp\":1,\"ignitionOn\":true,\"washerFluidLevel\":50}", ddb, clear);
        assertEquals("field read, not crossed", Collections.singleton("maintenance.washer_fluid_low"), clear);

        clear.clear();
        List<MaintenanceProcessor.MaintenanceAlert> raised = ev.evaluate(
                "{\"vehicleId\":\"V\",\"timestamp\":2,\"ignitionOn\":true,\"washerFluidLevel\":5,\"tire_pressure_fl\":33}", ddb, clear);
        assertEquals("crossed: raised, not clear", Collections.singleton("maintenance.flat_tire"), clear);
        assertEquals(1, raised.size());
        assertEquals("maintenance.washer_fluid_low", raised.get(0).type);

        clear.clear();
        ev.evaluate("{\"vehicleId\":\"V\",\"timestamp\":3,\"ignitionOn\":false,\"washerFluidLevel\":0}", ddb, clear);
        assertTrue("an engine-off zero on a '<' rule is skipped, not read", clear.isEmpty());

        clear.clear();
        ev.evaluate("{\"vehicleId\":\"V\",\"timestamp\":4,\"speed\":40}", ddb, clear);
        assertTrue("no field: nothing", clear.isEmpty());
    }

    // ── helpers ──────────────────────────────────────────────────────────────────

    private MaintenanceProcessor.MaintenanceHandler handler() throws Exception {
        MaintenanceProcessor.MaintenanceHandler h =
                new MaintenanceProcessor.MaintenanceHandler(ALERTS_TABLE, null, TRIPS_TABLE) {
                    @Override long nowMs() { return clock[0]; }
                };
        Field f = MaintenanceProcessor.MaintenanceHandler.class.getDeclaredField("dynamoDbClient");
        f.setAccessible(true);
        f.set(h, ddb);
        return h;
    }

    private List<Map<String, AttributeValue>> alertsOf(String vid, String type) {
        return ddb.alerts.values().stream()
                .filter(a -> vid.equals(str(a.get("vehicleId"))) && type.equals(str(a.get("alertType"))))
                .collect(Collectors.toList());
    }

    private List<Map<String, AttributeValue>> flatAlerts(String vid) { return alertsOf(vid, "maintenance.flat_tire"); }

    private List<Map<String, AttributeValue>> washerAlerts(String vid) { return alertsOf(vid, "maintenance.washer_fluid_low"); }

    /** A reading that arrives at its car time (processing time follows it). */
    private String flat(String vid, long ts, double psi) {
        clock[0] = ts;
        return "{\"vehicleId\":\"" + vid + "\",\"timestamp\":" + ts + ",\"ignitionOn\":true"
                + ",\"tire_pressure_fl\":" + psi + ",\"odometer\":12345}";
    }

    private String washer(String vid, long ts, double level) {
        clock[0] = ts;
        return "{\"vehicleId\":\"" + vid + "\",\"timestamp\":" + ts + ",\"ignitionOn\":true"
                + ",\"washerFluidLevel\":" + level + ",\"odometer\":12345}";
    }

    private static Map<String, AttributeValue> alert(String id, String vid, String code, String status, long ts) {
        Map<String, AttributeValue> a = new HashMap<>();
        a.put("alertId", s(id));
        a.put("vehicleId", s(vid));
        a.put("timestamp", AttributeValue.builder().n(String.valueOf(ts)).build());
        a.put("alertType", s("maintenance.flat_tire"));
        a.put("status", s(status));
        if (code != null) a.put("dtcCode", s(code));
        return a;
    }

    /** An ACTIVE C2206 row another producer wrote (the UDS path writes maintenanceAlertType too). */
    private static Map<String, AttributeValue> carRow(String vid, long ts, String source) {
        Map<String, AttributeValue> r = new HashMap<>();
        r.put("vehicleId", s(vid));
        r.put("timestamp", AttributeValue.builder().n(String.valueOf(ts)).build());
        r.put("dtcId", s("car" + ts));
        r.put("code", s("C2206"));
        r.put("activeCode", s("C2206"));
        r.put("status", s("ACTIVE"));
        r.put("source", s(source));
        r.put("severity", s("CRITICAL"));
        r.put("maintenanceAlertType", s("maintenance.flat_tire"));
        r.put("firstSeenAt", AttributeValue.builder().n(String.valueOf(ts)).build());
        r.put("lastSeenAt", AttributeValue.builder().n(String.valueOf(ts)).build());
        r.put("clearedDate", s(""));
        return r;
    }

    private static void clearStaticCaches() throws Exception {
        for (String name : new String[]{"DTC_CODE_TO_EVENT_ID_CACHE", "DTC_SEVERITY_CACHE_MP", "TRIP_CACHE"}) {
            Field f = MaintenanceProcessor.MaintenanceHandler.class.getDeclaredField(name);
            f.setAccessible(true);
            Object v = f.get(null);
            if (v instanceof Map && !java.lang.reflect.Modifier.isVolatile(f.getModifiers())) ((Map<?, ?>) v).clear();
            else f.set(null, null);
        }
    }

    private static Map<String, AttributeValue> rule(String eventId, String field, String op, String threshold,
                                                    int severity, String dtc) {
        Map<String, AttributeValue> r = new HashMap<>();
        r.put("event_id", s(eventId));
        r.put("category", s("maintenance"));
        r.put("description", s(eventId));
        r.put("condition_type", s("simple"));
        r.put("threshold_operator", s(op));
        r.put("threshold_value", AttributeValue.builder().n(threshold).build());
        r.put("severity", AttributeValue.builder().n(String.valueOf(severity)).build());
        if (dtc != null) r.put("dtc_code", s(dtc));
        r.put("json_fields", AttributeValue.builder().l(s(field)).build());
        return r;
    }

    private static AttributeValue s(String v) { return AttributeValue.builder().s(v).build(); }
}
