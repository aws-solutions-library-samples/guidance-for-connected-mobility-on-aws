package com.cms.telemetry;

import org.apache.flink.util.Collector;
import org.junit.After;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.lang.reflect.Field;
import java.util.*;
import java.util.stream.Collectors;

import static com.cms.telemetry.FakeDtcDynamoDb.str;
import static org.junit.Assert.*;

/**
 * A tire rule's episode ends only on readings of the wheel that raised it
 * (issues/2026-12-12-flat-tire-missing-wheel-clear/). Before the fix a frame that left out the flat
 * wheel, or sent it as null or a string, still read clear on the other wheels, so five minutes of
 * such frames auto-cleared an open C2206 and completed its alert (security review leftovers cycle 2
 * probe, CMS issues/2026-12-10-knickknacks-cms-batch/security-review-leftovers-cycle2.md).
 *
 * The rule is the staging flat-tire row (deployment/scripts/seed_vsa_demo_events.py): 12 fields, the
 * four wheels in three alias sets (tire_pressure_*, tiresXXPressure, tire_*), &lt; 15, C2206. Frames
 * here use the tire_pressure_* set unless a test says otherwise.
 * A "restart" is a new MaintenanceHandler over the same {@link FakeDtcDynamoDb}.
 */
public class MaintenanceProcessorFlatTireMissingWheelTest {

    private static final String ALERTS_TABLE = "cms-test-storage-maintenance-alerts";
    private static final String TRIPS_TABLE  = "cms-test-storage-trips";
    private static final Collector<String> NO_OP = new Collector<String>() {
        @Override public void collect(String r) {}
        @Override public void close() {}
    };
    private static final long T0 = 1_790_513_600_000L;
    private static final long MIN = 60_000L;
    private static final long HOLD = MaintenanceProcessor.MaintenanceHandler.CATALOG_CLEAR_HOLD_MS;
    private static final String[] WHEELS = {"tire_pressure_fl", "tire_pressure_fr", "tire_pressure_rl", "tire_pressure_rr"};
    private static final String[] STAGING_FIELDS = {
            "tire_pressure_fl", "tire_pressure_fr", "tire_pressure_rl", "tire_pressure_rr",
            "tiresFLPressure", "tiresFRPressure", "tiresRLPressure", "tiresRRPressure",
            "tire_fl", "tire_fr", "tire_rl", "tire_rr"};

    private FakeDtcDynamoDb ddb;
    private final long[] clock = {T0};

    @Before
    public void setUp() throws Exception {
        ddb = new FakeDtcDynamoDb();
        clearStaticCaches();
        ddb.catalog.add(tireRule());
        ddb.catalog.add(singleFieldRule("maintenance.washer_fluid_low", "washerFluidLevel", "10"));
    }

    @After
    public void tearDown() throws Exception {
        clearStaticCaches();
        assertEquals("MaintenanceProcessor sent a request DynamoDB would reject", Collections.emptyList(), ddb.validationErrors);
    }

    // ── the probe: frames without a usable reading of the flat wheel ──────────────

    /** Mutant: readsRaisingFieldsClear returns true → cleared, alert COMPLETED. */
    @Test
    public void framesThatLeaveOutTheFlatWheelNeverEndTheEpisode() throws Exception {
        assertStaysOpen("VEH-MW-ABSENT", null);
    }

    @Test
    public void framesWithTheFlatWheelNullNeverEndTheEpisode() throws Exception {
        assertStaysOpen("VEH-MW-NULL", "null");
    }

    @Test
    public void framesWithTheFlatWheelAsTheStringZeroNeverEndTheEpisode() throws Exception {
        assertStaysOpen("VEH-MW-STR", "\"0\"");
    }

    private void assertStaysOpen(String vid, String flWhileParked) throws Exception {
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(frame(vid, T0, 40, "0", "32", "32", "32"), NO_OP);
        assertEquals("the flat at speed raises C2206", 1, ddb.activeRowsWithCode(vid, "C2206").size());
        for (long t = T0 + 30_000L; t <= T0 + 12 * MIN; t += 30_000L) {
            h.flatMap(frame(vid, t, 0, flWhileParked, "32", "32", "32"), NO_OP);
        }
        assertEquals("12 min without a reading of the flat wheel: still ACTIVE", 1,
                ddb.activeRowsWithCode(vid, "C2206").size());
        assertEquals("and its alert still OPEN", List.of("OPEN"), statuses(vid));
    }

    // ── a real recovery still clears ─────────────────────────────────────────────

    @Test
    public void theFlatWheelReadingClearForTheHoldEndsTheEpisode() throws Exception {
        String vid = "VEH-MW-FIXED";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(frame(vid, T0, 40, "0", "32", "32", "32"), NO_OP);
        h.flatMap(frame(vid, T0 + MIN, 0, "33", "32", "32", "32"), NO_OP);
        h.flatMap(frame(vid, T0 + MIN + HOLD, 0, "33", "32", "32", "32"), NO_OP);
        assertEquals(0, ddb.activeRowsWithCode(vid, "C2206").size());
        assertEquals(List.of("COMPLETED"), statuses(vid));
    }

    /**
     * In VSS 6.1 units (threshold 103.42 kPa = 15 PSI, healthy tires ~230 kPa) a real recovery clears too.
     * Mutant (security review p237 c3 W1): the plausibility cap back in PSI (200) → 230 kPa is "no reading",
     * the episode never ends.
     */
    @Test
    public void inKpaTheFlatWheelReadingClearForTheHoldEndsTheEpisode() throws Exception {
        ddb.catalog.removeIf(r -> "maintenance.flat_tire".equals(str(r.get("event_id"))));
        Map<String, AttributeValue> kpa = tireRule();
        kpa.put("threshold_value", AttributeValue.builder().n("103.42").build());
        ddb.catalog.add(kpa);
        String vid = "VEH-MW-FIXED-KPA";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(frame(vid, T0, 40, "0", "230", "230", "230"), NO_OP);
        assertEquals("the flat at speed raises C2206", 1, ddb.activeRowsWithCode(vid, "C2206").size());
        h.flatMap(frame(vid, T0 + MIN, 0, "228", "230", "230", "230"), NO_OP);
        h.flatMap(frame(vid, T0 + MIN + HOLD, 0, "228", "230", "230", "230"), NO_OP);
        assertEquals(0, ddb.activeRowsWithCode(vid, "C2206").size());
        assertEquals(List.of("COMPLETED"), statuses(vid));
    }

    /** Only the raising wheel is needed: a sparse upload that carries just that wheel clears too. */
    @Test
    public void framesWithOnlyTheFlatWheelReadingClearEndTheEpisode() throws Exception {
        String vid = "VEH-MW-SPARSE-FL";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(frame(vid, T0, 40, "0", "32", "32", "32"), NO_OP);
        h.flatMap(frame(vid, T0 + MIN, 0, "33", null, null, null), NO_OP);
        h.flatMap(frame(vid, T0 + MIN + HOLD, 0, "33", null, null, null), NO_OP);
        assertEquals(0, ddb.activeRowsWithCode(vid, "C2206").size());
    }

    // ── two flat wheels: both must read clear ────────────────────────────────────

    @Test
    public void aSecondFlatWheelMustAlsoReadClear() throws Exception {
        String vid = "VEH-MW-TWO";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(frame(vid, T0, 40, "0", "32", "32", "32"), NO_OP);           // FL flat
        h.flatMap(frame(vid, T0 + MIN, 40, "33", "5", "32", "32"), NO_OP);     // FL fixed, FR flat
        for (long t = T0 + 2 * MIN; t <= T0 + 2 * MIN + 2 * HOLD; t += MIN) {
            h.flatMap(frame(vid, t, 0, "33", null, "32", "32"), NO_OP);         // FR left out
        }
        assertEquals("FR never read clear: still ACTIVE", 1, ddb.activeRowsWithCode(vid, "C2206").size());
        long c = T0 + 3 * MIN + 2 * HOLD;
        h.flatMap(frame(vid, c, 0, "33", "33", "32", "32"), NO_OP);
        h.flatMap(frame(vid, c + HOLD, 0, "33", "33", "32", "32"), NO_OP);
        assertEquals("both raising wheels clear for the hold: cleared", 0, ddb.activeRowsWithCode(vid, "C2206").size());
        assertEquals("one alert for the episode", 1, statuses(vid).size());
    }

    // ── two flat wheels in the raising frame (review p225 cycle 1 Critical) ─────

    /** Mutant: keep the evaluator's break after the first crossing → RR unrecorded → cleared with RR flat. */
    @Test
    public void bothWheelsFlatInTheRaisingFrameMustBothReadClear() throws Exception {
        String vid = "VEH-MW-TWO-ONE-FRAME";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(frame(vid, T0, 40, "0", "32", "32", "0"), NO_OP);
        for (long t = T0 + MIN; t <= T0 + MIN + 2 * HOLD; t += MIN) {
            h.flatMap(frame(vid, t, 0, "33", null, null, null), NO_OP);   // delta upload: RR unchanged, left out
        }
        assertEquals("RR never read clear: still ACTIVE", 1, ddb.activeRowsWithCode(vid, "C2206").size());
        assertEquals(List.of("OPEN"), statuses(vid));
        long c = T0 + 2 * MIN + 2 * HOLD;
        h.flatMap(frame(vid, c, 0, null, null, null, "33"), NO_OP);         // RR fixed, reported alone
        h.flatMap(frame(vid, c + HOLD, 0, null, null, null, "33"), NO_OP);
        assertEquals("both raising wheels have read clear, then the hold: cleared", 0,
                ddb.activeRowsWithCode(vid, "C2206").size());
    }

    /** Mutant: keep the clear wheels across a new trigger → FL's earlier clear reading still counts. */
    @Test
    public void aWheelReadClearBeforeANewTriggerMustReadClearAgain() throws Exception {
        String vid = "VEH-MW-RETRIGGER";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(frame(vid, T0, 40, "0", "32", "32", "0"), NO_OP);            // FL and RR flat
        h.flatMap(frame(vid, T0 + MIN, 0, "33", null, null, null), NO_OP);     // FL reads clear
        h.flatMap(frame(vid, T0 + 2 * MIN, 40, "0", null, null, null), NO_OP); // FL flat again
        for (long t = T0 + 3 * MIN; t <= T0 + 3 * MIN + 2 * HOLD; t += MIN) {
            h.flatMap(frame(vid, t, 0, null, null, null, "33"), NO_OP);         // only RR reported
        }
        assertEquals("FL has not read clear since it went flat again: still ACTIVE", 1,
                ddb.activeRowsWithCode(vid, "C2206").size());
    }

    /**
     * Review p225 cycle 3 Q1: RR reads clear, then a frame stamped after that reading but arriving
     * late says RR is flat. RR must read clear again. Mutant: keep a wheel whose clear reading is
     * older than its crossing → cleared with RR's latest reading at 0.
     */
    @Test
    public void aLateTriggerNewerThanTheWheelsClearReadingMakesItReadClearAgain() throws Exception {
        String vid = "VEH-MW-Q1";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(frame(vid, T0, 40, "0", "32", "32", "0"), NO_OP);              // FL and RR flat
        h.flatMap(frame(vid, T0 + MIN, 0, null, null, null, "33"), NO_OP);       // RR clear at +1m
        h.flatMap(frame(vid, T0 + 3 * MIN, 0, "33", null, null, null), NO_OP);   // FL clear: hold starts
        h.flatMap(frame(vid, T0 + 2 * MIN, 40, null, null, null, "0"), NO_OP);   // late: RR flat at +2m
        for (long t = T0 + 4 * MIN; t <= T0 + 3 * MIN + 2 * HOLD; t += MIN) {
            h.flatMap(frame(vid, t, 0, "33", null, null, null), NO_OP);
        }
        assertEquals("RR's latest reading is flat: still ACTIVE", 1, ddb.activeRowsWithCode(vid, "C2206").size());
        assertEquals(List.of("OPEN"), statuses(vid));
    }

    /**
     * Review p225 cycle 2 P3: with delta uploads a wheel that recovered is not resent. A later
     * trigger on another wheel must not make the recovered one read clear again. Mutant: empty
     * every wheel's clear reading on a trigger → stays ACTIVE for good.
     */
    @Test
    public void aWheelThatRecoveredStaysClearWhenAnotherWheelGoesFlat() throws Exception {
        String vid = "VEH-MW-P3";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(frame(vid, T0, 40, "0", "32", "32", "32"), NO_OP);              // FL flat
        h.flatMap(frame(vid, T0 + MIN, 0, "33", null, null, null), NO_OP);        // FL fixed (not resent)
        h.flatMap(frame(vid, T0 + 2 * MIN, 40, null, null, null, "0"), NO_OP);    // RR flat
        long c = T0 + 3 * MIN;
        h.flatMap(frame(vid, c, 0, null, null, null, "33"), NO_OP);                // RR fixed
        h.flatMap(frame(vid, c + HOLD, 0, null, null, null, "33"), NO_OP);
        assertEquals("both raising wheels read clear and the hold passed: cleared", 0,
                ddb.activeRowsWithCode(vid, "C2206").size());
    }

    // ── after a restart no raising wheel is known: every wheel must read clear ───

    /**
     * The restarted processor reads the open row back without its wheels, so all four must read
     * clear, in any one alias set and across sparse frames. Before p225 cycle 1 this needed all 12
     * aliases, which no car sends (review Warning 1).
     */
    @Test
    public void aRestartNeedsEveryWheelReadClearAcrossSparseFrames() throws Exception {
        String vid = "VEH-MW-RESTART";
        handler().flatMap(frame(vid, T0, 40, "0", "32", "32", "32"), NO_OP);
        MaintenanceProcessor.MaintenanceHandler r = handler();
        for (long t = T0 + MIN; t <= T0 + MIN + 2 * HOLD; t += MIN) {
            r.flatMap(frame(vid, t, 0, "33", null, null, null), NO_OP);
        }
        assertEquals("only FL known clear after the restart: still ACTIVE", 1, ddb.activeRowsWithCode(vid, "C2206").size());
        long c = T0 + 2 * MIN + 2 * HOLD;
        r.flatMap(frame(vid, c, 0, null, "32", null, null), NO_OP);
        r.flatMap(frame(vid, c + MIN, 0, null, null, "32", null), NO_OP);
        r.flatMap(frame(vid, c + 2 * MIN, 0, null, null, null, "32"), NO_OP);   // the set completes here
        r.flatMap(frame(vid, c + 2 * MIN + HOLD - 1, 0, "33", null, null, null), NO_OP);
        assertEquals("less than a hold since every wheel read clear: still ACTIVE", 1,
                ddb.activeRowsWithCode(vid, "C2206").size());
        r.flatMap(frame(vid, c + 2 * MIN + HOLD, 0, "33", null, null, null), NO_OP);
        assertEquals("a hold after every wheel read clear: cleared", 0, ddb.activeRowsWithCode(vid, "C2206").size());
    }

    /**
     * Review p225 cycle 2 P1: the first frame after the restart is a single-wheel trigger. Mutant:
     * don't mark an activation this JVM didn't create as wheels-unknown → cleared with RR flat.
     */
    @Test
    public void aSingleWheelTriggerAfterARestartDoesNotForgetTheOtherFlatWheel() throws Exception {
        String vid = "VEH-MW-RESTART-P1";
        handler().flatMap(frame(vid, T0, 40, "0", "32", "32", "0"), NO_OP);   // FL and RR flat
        MaintenanceProcessor.MaintenanceHandler r = handler();
        r.flatMap(frame(vid, T0 + MIN, 40, "0", null, null, null), NO_OP);    // FL again, RR left out
        for (long t = T0 + 2 * MIN; t <= T0 + 2 * MIN + 2 * HOLD; t += MIN) {
            r.flatMap(frame(vid, t, 0, "33", null, null, null), NO_OP);
        }
        assertEquals("RR not read since it was flat: still ACTIVE", 1, ddb.activeRowsWithCode(vid, "C2206").size());
        assertEquals(List.of("OPEN"), statuses(vid));
    }

    /** Review p225 cycle 2 P1b: a clear frame hydrates the episode first, then the single-wheel trigger. */
    @Test
    public void aSingleWheelTriggerAfterAHydratingClearFrameDoesNotForgetTheOtherFlatWheel() throws Exception {
        String vid = "VEH-MW-RESTART-P1B";
        handler().flatMap(frame(vid, T0, 40, "0", "32", "32", "0"), NO_OP);
        MaintenanceProcessor.MaintenanceHandler r = handler();
        r.flatMap(frame(vid, T0 + MIN, 0, null, "32", null, null), NO_OP);    // hydrates
        r.flatMap(frame(vid, T0 + 2 * MIN, 40, "0", null, null, null), NO_OP);
        for (long t = T0 + 3 * MIN; t <= T0 + 3 * MIN + 2 * HOLD; t += MIN) {
            r.flatMap(frame(vid, t, 0, "33", null, null, null), NO_OP);
        }
        assertEquals(1, ddb.activeRowsWithCode(vid, "C2206").size());
    }

    /**
     * Review p225 cycle 2 P4: a late trigger older than a running hold adds a wheel; that wheel's
     * first clear reading must start a new hold, not end the episode at once. Mutant: don't
     * restart the hold when a late trigger adds a wheel → cleared on RR's first clear reading.
     */
    @Test
    public void aLateTriggerForAnotherWheelRestartsTheHoldFromThatWheelsClearReading() throws Exception {
        String vid = "VEH-MW-LATE";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(frame(vid, T0, 40, "0", "32", "32", "32"), NO_OP);
        h.flatMap(frame(vid, T0 + 2 * MIN, 0, "33", null, null, null), NO_OP);   // hold starts
        h.flatMap(frame(vid, T0 + MIN, 40, null, null, null, "0"), NO_OP);       // late: RR flat at T0+1m
        long rrClear = T0 + 2 * MIN + HOLD + MIN;
        h.flatMap(frame(vid, rrClear, 0, null, null, null, "33"), NO_OP);
        assertEquals("RR's first clear reading starts a hold, it doesn't end the episode", 1,
                ddb.activeRowsWithCode(vid, "C2206").size());
        h.flatMap(frame(vid, rrClear + HOLD, 0, "33", null, null, "33"), NO_OP);
        assertEquals("a hold after RR read clear: cleared", 0, ddb.activeRowsWithCode(vid, "C2206").size());
    }

    @Test
    public void aRestartClearsOnAFullFourWheelRecoveryInAnotherAliasSet() throws Exception {
        String vid = "VEH-MW-RESTART-ALIAS";
        handler().flatMap(frame(vid, T0, 40, "0", "32", "32", "32"), NO_OP);
        MaintenanceProcessor.MaintenanceHandler r = handler();
        r.flatMap(aliasFrame(vid, T0 + MIN, 33, 32, 32, 32), NO_OP);
        r.flatMap(aliasFrame(vid, T0 + MIN + HOLD, 33, 32, 32, 32), NO_OP);
        assertEquals(0, ddb.activeRowsWithCode(vid, "C2206").size());
    }

    // ── what counts as a clear reading of the flat wheel ──────────────────────────

    @Test
    public void theFlatWheelAsANonZeroStringDoesNotReadClear() throws Exception {
        String vid = "VEH-MW-STR33";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(frame(vid, T0, 40, "0", "32", "32", "32"), NO_OP);
        for (long t = T0 + MIN; t <= T0 + MIN + 2 * HOLD; t += MIN) {
            h.flatMap(frame(vid, t, 0, "\"33\"", "32", "32", "32"), NO_OP);
        }
        assertEquals(1, ddb.activeRowsWithCode(vid, "C2206").size());
    }

    @Test
    public void theFlatWheelReadClearUnderAnotherAliasCounts() throws Exception {
        String vid = "VEH-MW-ALIAS";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(frame(vid, T0, 40, "0", "32", "32", "32"), NO_OP);        // raised on tire_pressure_fl
        h.flatMap(aliasFrame(vid, T0 + MIN, 33, 32, 32, 32), NO_OP);         // tiresFLPressure
        h.flatMap(aliasFrame(vid, T0 + MIN + HOLD, 33, 32, 32, 32), NO_OP);
        assertEquals(0, ddb.activeRowsWithCode(vid, "C2206").size());
    }

    @Test
    public void wheelKeysNormaliseTheCatalogAliases() {
        for (String f : STAGING_FIELDS) {
            String k = EventCatalogEvaluator.wheelKey(f);
            assertTrue(f + " → " + k, Set.of("fl", "fr", "rl", "rr").contains(k));
            assertEquals(f, f.toLowerCase(Locale.ROOT).replace("tires", "").replace("pressure", "")
                    .replace("tire_", "").replace("_", "").substring(0, 2), k);
        }
        assertEquals("tpms", EventCatalogEvaluator.wheelKey("tpms"));
        assertEquals("fl", EventCatalogEvaluator.wheelKey("tpmsFlPress"));
        assertEquals("rr", EventCatalogEvaluator.wheelKey("tpms_rr"));
        assertEquals("tpmsfltemp", EventCatalogEvaluator.wheelKey("tpmsFlTemp"));
    }

    // ── other rules are unchanged ────────────────────────────────────────────────

    @Test
    public void aSingleFieldRuleStillEndsOnAnyClearReading() throws Exception {
        String vid = "VEH-MW-WASHER";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(washer(vid, T0, 5), NO_OP);
        h.flatMap(washer(vid, T0 + MIN, 50), NO_OP);
        h.flatMap(washer(vid, T0 + MIN + HOLD, 50), NO_OP);
        h.flatMap(washer(vid, T0 + MIN + HOLD + MIN, 5), NO_OP);
        assertEquals("the washer episode ended, so the next low level alerts again", 2,
                alertsOf(vid, "maintenance.washer_fluid_low").size());
    }

    // ── helpers ──────────────────────────────────────────────────────────────────

    // ── out-of-range readings and frames without car time (security review p225 cycle 1) ──

    /** Mutant: drop the plausible-range check in evaluateSimple → one sentinel reading then frames without FL clear. */
    @Test
    public void anOutOfRangeReadingOfTheFlatWheelIsNoClearReading() throws Exception {
        // In kPa (VSS 6.1): the 255 and 65535 PSI sentinels converted, an overflow, just over the cap.
        for (String sentinel : new String[]{"1758.16", "451848.7", "1e400", "1379.5"}) {
            String vid = "VEH-MW-SENTINEL-" + sentinel;
            MaintenanceProcessor.MaintenanceHandler h = handler();
            h.flatMap(frame(vid, T0, 40, "0", "32", "32", "32"), NO_OP);
            h.flatMap(frame(vid, T0 + MIN, 0, sentinel, "32", "32", "32"), NO_OP);
            for (long t = T0 + 2 * MIN; t <= T0 + 2 * MIN + 2 * HOLD; t += MIN) {
                h.flatMap(frame(vid, t, 0, null, "32", "32", "32"), NO_OP);
            }
            assertEquals("FL " + sentinel + " is no reading of FL: still ACTIVE", 1,
                    ddb.activeRowsWithCode(vid, "C2206").size());
            assertEquals(List.of("OPEN"), statuses(vid));
        }
    }

    @Test
    public void thePlausibleTirePressureBound() {
        assertTrue(EventCatalogEvaluator.plausibleTirePressure(0.0));
        assertTrue(EventCatalogEvaluator.plausibleTirePressure(EventCatalogEvaluator.MAX_PLAUSIBLE_TIRE_KPA));
        assertFalse(EventCatalogEvaluator.plausibleTirePressure(EventCatalogEvaluator.MAX_PLAUSIBLE_TIRE_KPA + 0.1));
        assertTrue("a healthy 35 PSI tire in kPa", EventCatalogEvaluator.plausibleTirePressure(241.3));
        assertFalse(EventCatalogEvaluator.plausibleTirePressure(Double.POSITIVE_INFINITY));
        assertFalse(EventCatalogEvaluator.plausibleTirePressure(Double.NaN));
        assertFalse(EventCatalogEvaluator.plausibleTirePressure(-1.0));
    }

    /**
     * Processing time an hour ahead of the car's time. A clear frame without a timestamp would be
     * timed at processing time, later than every later-arriving crossing, and end the episode.
     * Mutant: drop the usableReportTime return in noteCatalogClears → cleared with FL reading 0.
     */
    @Test
    public void aFrameWithoutCarTimeSaysNothingOnTheClearPath() throws Exception {
        String vid = "VEH-MW-NO-TS";
        long ahead = 60 * MIN;
        MaintenanceProcessor.MaintenanceHandler h = handler();
        String raise = frame(vid, T0, 40, "0", "32", "32", "32");
        clock[0] = T0 + ahead;
        h.flatMap(raise, NO_OP);
        assertEquals(1, ddb.activeRowsWithCode(vid, "C2206").size());
        String clear = untimed(frame(vid, T0, 0, "33", "32", "32", "32"));
        clock[0] = T0 + ahead;
        h.flatMap(clear, NO_OP);
        for (long t = T0 + MIN; t <= T0 + 4 * MIN; t += MIN) {
            String flat = frame(vid, t, 40, "0", "32", "32", "32");
            clock[0] = T0 + ahead + (t - T0);
            h.flatMap(flat, NO_OP);
        }
        String sparse = untimed(frame(vid, T0, 0, null, "32", "32", "32"));
        clock[0] = T0 + ahead + HOLD + 5 * MIN;
        h.flatMap(sparse, NO_OP);
        assertEquals("FL still reads 0: still ACTIVE", 1, ddb.activeRowsWithCode(vid, "C2206").size());
        assertEquals(List.of("OPEN"), statuses(vid));
    }

    @Test
    public void usableReportTime() {
        assertTrue(MaintenanceProcessor.MaintenanceHandler.usableReportTime("1790513600000"));
        assertTrue(MaintenanceProcessor.MaintenanceHandler.usableReportTime("1790513600000.5"));
        assertFalse(MaintenanceProcessor.MaintenanceHandler.usableReportTime(null));
        assertFalse(MaintenanceProcessor.MaintenanceHandler.usableReportTime(" "));
        assertFalse(MaintenanceProcessor.MaintenanceHandler.usableReportTime("2026-12-12T00:00:00Z"));
    }

    /**
     * A crossing and a clear reading of the flat wheel at the same car millisecond: the crossing
     * wins, so FL's clear reading is dropped. Mutant: {@code clearAt <= triggerCarMs} → {@code <}.
     */
    @Test
    public void aCrossingAtTheSameMillisecondAsAClearReadingDropsTheClearReading() throws Exception {
        String vid = "VEH-MW-SAME-MS";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(frame(vid, T0, 40, "0", "32", "32", "32"), NO_OP);
        h.flatMap(frame(vid, T0 + MIN, 0, "33", "32", "32", "32"), NO_OP);
        h.flatMap(frame(vid, T0 + MIN, 40, "0", "32", "32", "32"), NO_OP);
        for (long t = T0 + 2 * MIN; t <= T0 + 2 * MIN + 2 * HOLD; t += MIN) {
            h.flatMap(frame(vid, t, 0, null, "32", "32", "32"), NO_OP);
        }
        assertEquals("FL crossed again at its clear reading's millisecond: still ACTIVE", 1,
                ddb.activeRowsWithCode(vid, "C2206").size());
    }

    /**
     * A broken sensor on one wheel doesn't stop a no-DTC low-pressure episode raised on another from
     * ending and raising again (security review p225 cycle 2 S3). Mutant: veto the frame on an
     * out-of-range value → the episode never ends → one alert, not two.
     */
    @Test
    public void aSentinelOnAnotherWheelDoesNotStopALowPressureEpisodeFromEnding() throws Exception {
        Map<String, AttributeValue> p2 = singleFieldRule("maintenance.tire_pressure", WHEELS[0], "25");
        p2.put("severity", AttributeValue.builder().n("2").build());
        p2.put("json_fields", AttributeValue.builder().l(Arrays.stream(WHEELS).map(
                MaintenanceProcessorFlatTireMissingWheelTest::s).collect(Collectors.toList())).build());
        ddb.catalog.add(p2);
        String vid = "VEH-MW-P2-SENTINEL";
        MaintenanceProcessor.MaintenanceHandler h = handler();
        h.flatMap(frame(vid, T0, 40, "20", "32", "32", "32"), NO_OP);
        for (long t = T0 + MIN; t <= T0 + MIN + 2 * HOLD; t += MIN) {
            h.flatMap(frame(vid, t, 40, "32", "255", "32", "32"), NO_OP);
        }
        h.flatMap(frame(vid, T0 + 3 * MIN + 2 * HOLD, 40, "20", "255", "32", "32"), NO_OP);
        assertEquals("FL low, recovered, low again: two alerts", 2,
                alertsOf(vid, "maintenance.tire_pressure").size());
    }

    /** The frame without its timestamp field. */
    private static String untimed(String frame) {
        String out = frame.replaceFirst(",\"timestamp\":\\d+", "");
        assertFalse(out.contains("timestamp"));
        return out;
    }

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

    /** A frame at car time {@code ts}; a null wheel value leaves that field out. */
    private String frame(String vid, long ts, double speed, String fl, String fr, String rl, String rr) {
        clock[0] = ts;
        StringBuilder b = new StringBuilder("{\"vehicleId\":\"" + vid + "\",\"timestamp\":" + ts
                + ",\"ignitionOn\":true,\"speed\":" + speed + ",\"odometer\":12345");
        String[] vals = {fl, fr, rl, rr};
        for (int i = 0; i < 4; i++) {
            if (vals[i] != null) b.append(",\"").append(WHEELS[i]).append("\":").append(vals[i]);
        }
        return b.append("}").toString();
    }

    /** A frame in the tiresXXPressure alias set. */
    private String aliasFrame(String vid, long ts, double fl, double fr, double rl, double rr) {
        clock[0] = ts;
        return "{\"vehicleId\":\"" + vid + "\",\"timestamp\":" + ts + ",\"ignitionOn\":true,\"speed\":0"
                + ",\"tiresFLPressure\":" + fl + ",\"tiresFRPressure\":" + fr
                + ",\"tiresRLPressure\":" + rl + ",\"tiresRRPressure\":" + rr + ",\"odometer\":12345}";
    }

    private String washer(String vid, long ts, double level) {
        clock[0] = ts;
        return "{\"vehicleId\":\"" + vid + "\",\"timestamp\":" + ts + ",\"ignitionOn\":true"
                + ",\"washerFluidLevel\":" + level + ",\"odometer\":12345}";
    }

    private List<Map<String, AttributeValue>> alertsOf(String vid, String type) {
        return ddb.alerts.values().stream()
                .filter(a -> vid.equals(str(a.get("vehicleId"))) && type.equals(str(a.get("alertType"))))
                .collect(Collectors.toList());
    }

    private List<String> statuses(String vid) {
        return alertsOf(vid, "maintenance.flat_tire").stream().map(a -> str(a.get("status"))).collect(Collectors.toList());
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

    private static Map<String, AttributeValue> tireRule() {
        Map<String, AttributeValue> r = singleFieldRule("maintenance.flat_tire", WHEELS[0], "15");
        r.put("severity", AttributeValue.builder().n("4").build());
        r.put("dtc_code", s("C2206"));
        r.put("json_fields", AttributeValue.builder().l(Arrays.stream(STAGING_FIELDS).map(
                MaintenanceProcessorFlatTireMissingWheelTest::s).collect(Collectors.toList())).build());
        return r;
    }

    private static Map<String, AttributeValue> singleFieldRule(String eventId, String field, String threshold) {
        Map<String, AttributeValue> r = new HashMap<>();
        r.put("event_id", s(eventId));
        r.put("category", s("maintenance"));
        r.put("description", s(eventId));
        r.put("condition_type", s("simple"));
        r.put("threshold_operator", s("<"));
        r.put("threshold_value", AttributeValue.builder().n(threshold).build());
        r.put("severity", AttributeValue.builder().n("1").build());
        r.put("json_fields", AttributeValue.builder().l(s(field)).build());
        return r;
    }

    private static AttributeValue s(String v) { return AttributeValue.builder().s(v).build(); }
}
