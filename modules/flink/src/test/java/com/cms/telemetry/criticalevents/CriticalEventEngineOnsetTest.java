// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.junit.After;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.junit.runners.Parameterized;

import java.io.InputStream;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collection;
import java.util.List;

import static org.junit.Assert.*;

/**
 * Security g6 c1 W1: the crash rows ({@code crash_stopped}, {@code crash_silent}, both {@code alert_group: crash},
 * {@code once_per_onset_of: 1407}) notify once per crash latch onset. A latch held past {@code max_open_ms} (12 h)
 * doesn't re-send the P0 on the next stop or the next 30 s silence, whichever row alerted first; a cleared latch
 * (1407 == 0 held 60 s) and a new 0 → 1 edge alert again; the onset survives a checkpoint restore. The rows are the
 * fixture's ({@code stage2-rules.vss.json}). Processing time runs {@link #LAG} behind car time.
 *
 * <p>Mutants (decisions log): onset check removed ({@code onsetSuppresses} always false) → the expiry tests fail;
 * onset not shared across the group ({@code onsetKey} by event id) →
 * {@link #silentAlertedThenExpired_laterStop_noStoppedEpisode} fails.
 *
 * <p>Fix B7 (review b6 c1) mutants, each caught: future-dated readings applied (no {@code FUTURE_TOLERANCE_MS} skip
 * in {@code updateOnsets}) → {@link #futureDatedLatchReading_skipped_nextCrashAlerts}; edge only after a reset
 * ({@code lastValue != 1} → {@code lastValue == -1}) → {@link #newOnsetAfterExpiry_viaShortZero_noCleared_alerts};
 * {@code reset()} a no-op → {@link #trackerReset_startsNewOnset} and
 * {@link #clearedByReadingsTrackerSkipped_resetLetsNextCrashAlert}; promotion-path onset check removed →
 * {@link #staleEpisodeOpenedInWindow_notPromotedAfterWindow}; counter per record → {@link
 * #latchHeldPastExpiry_laterStopAndLaterSilence_noSecondEpisode_counted}; bounds from the first row only →
 * {@link #boundsUnion_narrowRowDoesNotHideZero_newCrashAlerts} (since fix B8); validator {@code asInt()} without range check →
 * {@link #validator_refusesNegativeAndOutOfIntRange}.
 *
 * <p>Fix B8 (review b6 c2): every test runs on the heap and the RocksDB backend (W1: on RocksDB {@code get} returns a
 * copy, so a dropped write-back shows only there; X1 {@code noteSuppressed} not written back and X3
 * {@code markAlerted} not written back are caught on RocksDB). W2: a latch reading counts when ANY declaring input
 * accepts it ({@link #boundsUnion_narrowRowDoesNotHideZero_newCrashAlerts}). S1: X4 ({@code noteSuppressed} ignores an
 * onset change) → {@link #newOnsetViaEdge_suppressedAgain_countedAgain}. S2: X5 (a newer same-value reading not
 * written) → {@link #latchHeldPastStateTtl_readingsRefreshTracker_noNewEpisode}.
 *
 * <p>Fix B9 (review b6 c3 W1): a 0 older than the tracker's last reading but dated after the current onset ends it.
 * M1 (late-0 rule removed) → {@link #crashBViaLateZero_heldPastItsExpiry_noReAlert} (fix B10, review b6 c4 S1: B
 * alerts anyway through the {@code maxZeroCarMs} term but keeps A's onset value, so its held latch re-sends after 12 h)
 * and {@link #tracker_lateZero_newOnsetOnlyWhenAfterOnset}; {@link #outOfOrderResetZeros_afterCrashB_crashBAlerts}
 * does not catch M1. M2 (late 0 accepted regardless of car time) →
 * {@link #lateZeroDatedBeforeAlertedOnset_stillSuppressed}. M3 (the {@code maxZeroCarMs} term dropped from
 * {@code suppresses}) survives by design: the term is defensive.
 *
 * <p>Fix B13 (security g6 c4 W1 + S1; the transient live span is gone, gap handling is in keyed state). Mutants, each
 * caught on both backends: disabled rows not fed → the three {@code latchResetWhileRowsDisabled_*} tests; orphan
 * trackers not deleted → {@link #latchResetWhileRowsDeleted_reAdded_restart_crashBNotifies}; inconsistent keys not fed
 * → {@link #latchResetDuringInconsistentWindow_consistentAgain_restart_crashBNotifies}; fingerprint check removed →
 * {@link #lowerSeverityAlerted_restoredWithP0Rows_crashStoppedNotifies} and its in-run twin.
 *
 * <p>Fix B14 (security g6 c5 W1): the trackers take every latch reading of exactly 0 or 1 whatever the rows' bounds,
 * and the validator refuses a latch input not covering [0, 1]. The engine tests below build the narrowed rows past
 * the validator ({@link #latchBounded}) to pin the engine's own guard. Mutant (a) (only in-bounds readings fed) →
 * {@link #c51_latchResetWhileRowsDisabledAndNarrowed_crashBNotifies} and
 * {@link #c53_rowsNarrowedPermanently_eachCrashNotifies}, both backends; mutant (b) (validator refusal removed) →
 * {@code EventRuleValidatorStage2Test#oncePerOnsetLatch_*}.
 */
@RunWith(Parameterized.class)
public class CriticalEventEngineOnsetTest {

    @Parameterized.Parameters(name = "{0}")
    public static Collection<Object[]> backends() {
        return Arrays.asList(new Object[][] {{"heap"}, {"rocksdb"}});
    }

    private final boolean rocks;

    public CriticalEventEngineOnsetTest(String backend) {
        this.rocks = backend.equals("rocksdb");
    }

    private static final ObjectMapper MAPPER = new ObjectMapper();
    private static final String STOPPED = "critical_event.crash_stopped";
    private static final String SILENT = "critical_event.crash_silent";
    private static final String V = "V-CRASH";
    private static final long T0 = 1_700_000_000_000L;
    private static final long LAG = 500L;
    private static final long S = 1_000L;
    private static final long H = 3_600_000L;
    /** Past both crash rows' 12 h expiry (and the expiry timers) from any episode opened in the first minutes. */
    private static final long LATER = 13 * H;
    /** Processing time past both rows' 12 h expiry of an episode opened in the first minute, before {@link #LATER}. */
    private static final long EXPIRED_AT = T0 + 12 * H + 10 * 60 * S;

    private static int seq = 0;
    private final List<EngineHarness> open = new ArrayList<>();
    private final List<KeyedOneInputStreamOperatorTestHarness<String, String, String>> raw = new ArrayList<>();

    @After
    public void closeAll() throws Exception {
        for (EngineHarness e : open) e.close();
        for (KeyedOneInputStreamOperatorTestHarness<String, String, String> h : raw) h.close();
    }

    // ── fixture ───────────────────────────────────────────────────────────────

    static SignalCatalog catalog() {
        List<SignalCatalog.Entry> e = new ArrayList<>();
        e.add(new SignalCatalog.Entry(66, "speed", List.of(), "km/h", null, null));
        e.add(new SignalCatalog.Entry(1407, "crash_detected", List.of(), "bool", null, null));
        return SignalCatalog.of(e);
    }

    /** The two crash rows of {@code stage2-rules.vss.json} (enabled there). */
    static List<ObjectNode> crashRows() throws Exception {
        List<ObjectNode> out = new ArrayList<>();
        try (InputStream in = CriticalEventEngineOnsetTest.class.getResourceAsStream(
                "/critical-events/rules/stage2-rules.vss.json")) {
            assertNotNull(in);
            for (JsonNode n : MAPPER.readTree(in)) {
                String id = n.path("event_id").asText();
                if (id.equals(STOPPED) || id.equals(SILENT)) out.add((ObjectNode) n.deepCopy());
            }
        }
        assertEquals(2, out.size());
        for (ObjectNode r : out) {
            assertEquals("fixture row carries the field", 1407, r.path("once_per_onset_of").asInt());
            assertTrue(r.path("enabled").asBoolean());
        }
        return out;
    }

    private EngineHarness start(List<ObjectNode> rows) throws Exception {
        return startRules(EngineHarness.rules(new ArrayList<JsonNode>(rows), catalog()));
    }

    private EngineHarness startRules(List<EventRule> rules) throws Exception {
        SignalCatalog cat = catalog();
        String id = "onset-" + (seq++);
        EngineHarness e = rocks ? EngineHarness.startWithRocksDb(id, rules, cat) : EngineHarness.start(id, rules, cat);
        open.add(e);
        return e;
    }

    /**
     * {@code rule} with its 1407 latch input bounded to [{@code min}, {@code max}] and {@code enabled} set: a row the
     * validator refuses since fix B14 (c5 W1), built past it so the engine's own guard is tested.
     */
    static EventRule latchBounded(EventRule rule, double min, double max, boolean enabled) {
        List<EventRule.Form> forms = new ArrayList<>();
        for (EventRule.Form f : rule.forms) {
            List<EventRule.Input> inputs = new ArrayList<>();
            for (EventRule.Input i : f.inputs)
                inputs.add(i.signalId == 1407 ? new EventRule.Input(i.signalId, i.unit, i.maxIntervalMs, min, max) : i);
            forms.add(new EventRule.Form(f.name, f.terms, f.clear, inputs, f.holdMs, f.absenceMs));
        }
        return new EventRule(rule.eventId, rule.ruleVersion, rule.alertCode, rule.severityHint, rule.ruleType, forms,
                rule.requiresEngine, enabled, rule.powertrains, rule.alertGroup, rule.outsideKnownPlaces,
                rule.carForm, rule.oncePerOnsetOf);
    }

    /** Both crash rows with the latch bounded to [{@code min}, {@code max}] (see {@link #latchBounded}). */
    private static List<EventRule> crashRulesBounded(double min, double max, boolean enabled) throws Exception {
        List<EventRule> out = new ArrayList<>();
        for (EventRule r : EngineHarness.rules(new ArrayList<JsonNode>(crashRows()), catalog()))
            out.add(latchBounded(r, min, max, enabled));
        return out;
    }

    private static Records crash(long carTimeMs, double latch, double speed) {
        return Records.sim(V, carTimeMs).put("crash_detected", latch).put("speed", speed);
    }

    /** Readings every 10 s from {@code fromCarMs}, {@code n} of them; returns the last car time. */
    private static long talk(EngineHarness e, long fromCarMs, int n, double latch, double speed) throws Exception {
        long t = fromCarMs;
        for (int i = 0; i < n; i++) {
            t = fromCarMs + i * 10 * S;
            e.feed(crash(t, latch, speed), t + LAG);
        }
        return t;
    }

    private static int count(EngineHarness e, String eventId) {
        return e.store.episodes(V, eventId).size();
    }

    /** Crash, stop: crash_stopped notifies; key-off silence: crash_silent opens while crash_stopped is open. */
    private static void crashThenKeyOff(EngineHarness e) throws Exception {
        long last = talk(e, T0, 3, 1, 0);
        assertEquals("crash_stopped opens on the third reading", 1, count(e, STOPPED));
        assertTrue(e.store.episodes(V, STOPPED).get(0).notified);
        e.advanceTo(last + LAG + 30 * S);
        assertEquals("crash_silent opens inside the first alert's window (status update in AVX)", 1, count(e, SILENT));
        e.advanceTo(EXPIRED_AT);
        assertEquals(Episode.Status.EXPIRED, e.store.episodes(V, STOPPED).get(0).status);
        assertEquals(Episode.Status.EXPIRED, e.store.episodes(V, SILENT).get(0).status);
    }

    // ── tests ─────────────────────────────────────────────────────────────────

    @Test
    public void latchHeldPastExpiry_laterStopAndLaterSilence_noSecondEpisode_counted() throws Exception {
        EngineHarness e = start(crashRows());
        crashThenKeyOff(e);
        long suppressedBefore = e.engine.onsetSuppressed();
        long last = talk(e, T0 + LATER, 5, 1, 0); // latch still 1, car stopped again
        assertEquals("no second crash_stopped for the same onset", 1, count(e, STOPPED));
        assertEquals("counted once for the onset and row, not per record", suppressedBefore + 1,
                e.engine.onsetSuppressed());
        long afterStop = e.engine.onsetSuppressed();
        e.advanceTo(last + LAG + 31 * S);
        assertEquals("no second crash_silent for the same onset", 1, count(e, SILENT));
        assertEquals("the silence is counted too", afterStop + 1, e.engine.onsetSuppressed());
        assertEquals(1, e.store.notifiedCount(V, STOPPED));
        assertEquals(1, e.store.notifiedCount(V, SILENT));
    }

    /** Control: the same rows without once_per_onset_of reopen after expiry (what W1 described). */
    @Test
    public void control_withoutField_reopensAfterExpiry() throws Exception {
        List<ObjectNode> rows = crashRows();
        for (ObjectNode r : rows) r.remove("once_per_onset_of");
        EngineHarness e = start(rows);
        crashThenKeyOff(e);
        long last = talk(e, T0 + LATER, 5, 1, 0);
        assertEquals(2, count(e, STOPPED));
        e.advanceTo(last + LAG + 31 * S);
        assertEquals(2, count(e, SILENT));
        assertEquals(0L, e.engine.onsetSuppressed());
    }

    @Test
    public void silentAlertedThenExpired_laterStop_noStoppedEpisode() throws Exception {
        EngineHarness e = start(crashRows());
        e.feed(crash(T0, 1, 50), T0 + LAG); // crash at speed, then the telematics unit goes quiet
        e.advanceTo(T0 + LAG + 30 * S);
        assertEquals(1, count(e, SILENT));
        assertEquals(0, count(e, STOPPED));
        e.advanceTo(EXPIRED_AT);
        assertEquals(Episode.Status.EXPIRED, e.store.episodes(V, SILENT).get(0).status);
        talk(e, T0 + LATER, 5, 1, 0); // the car comes back, latch still set, stopped
        assertEquals("the group's onset was alerted by crash_silent", 0, count(e, STOPPED));
        assertTrue(e.engine.onsetSuppressed() > 0);
    }

    @Test
    public void latchClearedThenSetAgain_twoNotifiedEpisodes() throws Exception {
        EngineHarness e = start(crashRows());
        long last = talk(e, T0, 3, 1, 0);
        assertEquals(1, count(e, STOPPED));
        last = talk(e, last + 10 * S, 8, 0, 0); // 1407 == 0 for 70 s: clear holds 60 s
        assertEquals(Episode.Status.CLEARED, e.store.episodes(V, STOPPED).get(0).status);
        e.advanceTo(last + LAG + H);
        assertEquals("a FALSE last reading arms no silence", 0, count(e, SILENT));
        talk(e, T0 + LATER, 5, 1, 0); // a new crash, past the first alert's window
        assertEquals("a new onset alerts", 2, count(e, STOPPED));
        assertEquals(2, e.store.notifiedCount(V, STOPPED));
        assertEquals(0L, e.engine.onsetSuppressed());
    }

    @Test
    public void restoreFromCheckpoint_keepsOnset() throws Exception {
        EngineHarness e = start(crashRows());
        crashThenKeyOff(e);
        long pt = EXPIRED_AT;
        OperatorSubtaskState snap = e.h.snapshot(1L, pt);
        e.h.close();
        e.h = null;

        CriticalEventEngine engine2 = new CriticalEventEngine(FixedRuleSource.ref(e.id),
                InMemoryEpisodeStore.factory(e.id), v -> null);
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h2 = new KeyedOneInputStreamOperatorTestHarness<>(
                new KeyedProcessOperator<>(engine2), CriticalEventEngine.VEHICLE_ID, Types.STRING);
        raw.add(h2);
        if (rocks) h2.setStateBackend(new org.apache.flink.contrib.streaming.state.EmbeddedRocksDBStateBackend());
        h2.initializeState(snap);
        h2.open();
        h2.setStateTtlProcessingTime(pt);
        h2.setProcessingTime(pt);
        long last = T0 + LATER;
        for (int i = 0; i < 5; i++) {
            last = T0 + LATER + i * 10 * S;
            h2.setStateTtlProcessingTime(last + LAG);
            h2.setProcessingTime(last + LAG);
            h2.processElement(crash(last, 1, 0).json(), last + LAG);
        }
        h2.setProcessingTime(last + LAG + 31 * S);
        assertEquals("restored onset: no second crash_stopped", 1, count(e, STOPPED));
        assertEquals("restored onset: no second crash_silent", 1, count(e, SILENT));
        assertTrue(engine2.onsetSuppressed() > 0);
    }

    /**
     * W1: crash A alerted and expired with the latch held; one reading dated a day ahead; the latch goes 0 briefly;
     * crash B sets it again. The future-dated reading must not reach the tracker, or it hides the 0 and crash B is
     * taken for A's onset and never alerts. Once car time passes the glitch, crash B notifies (as without the field).
     */
    @Test
    public void futureDatedLatchReading_skipped_nextCrashAlerts() throws Exception {
        EngineHarness e = start(crashRows());
        talk(e, T0, 3, 1, 0);
        e.advanceTo(EXPIRED_AT);
        long t = T0 + LATER;
        e.feed(crash(t + 24 * H, 1, 0), t + LAG); // one clock glitch: car time a day ahead
        talk(e, t + 10 * S, 3, 0, 0);            // latch reset (no episode open, so no CLEARED)
        talk(e, t + 2 * H, 3, 1, 0);             // crash B
        e.advanceTo(t + 2 * H + 30 * S + LAG + 40 * S);
        long t2 = t + 24 * H + H;                // car time past the glitch, latch still set, stopped
        talk(e, t2, 3, 1, 0);
        e.advanceTo(t2 + 3 * H);
        assertEquals("crash B notifies", 2, e.store.notifiedCount(V, STOPPED));
    }

    /**
     * W2: crash A alerted and expired (no CLEARED: nothing was open when the latch reset). The latch reads 0 for 20 s
     * (under the 60 s clear hold), then 1 again: the 0 → 1 edge is a new onset and crash B alerts.
     */
    @Test
    public void newOnsetAfterExpiry_viaShortZero_noCleared_alerts() throws Exception {
        EngineHarness e = start(crashRows());
        talk(e, T0, 3, 1, 0);
        e.advanceTo(EXPIRED_AT);
        assertEquals(Episode.Status.EXPIRED, e.store.episodes(V, STOPPED).get(0).status);
        long t = T0 + LATER;
        talk(e, t, 3, 0, 0);             // latch reset at the body shop, short
        talk(e, t + 20 * H, 3, 1, 0);    // crash B, stopped
        assertEquals("crash B alerts", 2, count(e, STOPPED));
        assertEquals(2, e.store.notifiedCount(V, STOPPED));
        for (InMemoryEpisodeStore.Stored ep : e.store.episodes(V, STOPPED)) assertNotEquals(Episode.Status.CLEARED, ep.status);
        assertEquals(0L, e.engine.onsetSuppressed());
    }

    /** S2: reset() forgets the alerted onset even when the tracker never saw the latch go 0. */
    @Test
    public void trackerReset_startsNewOnset() {
        OnsetTracker t = new OnsetTracker();
        assertTrue(t.onReading(1, 100));
        assertFalse("a repeat of the last reading changes nothing", t.onReading(1, 100));
        assertTrue(t.markAlerted(1_000, "fp"));
        assertFalse("the first alert fixes the window", t.markAlerted(5_000, "fp"));
        assertTrue(t.suppresses(1_001));
        assertTrue(t.noteSuppressed("a"));
        assertFalse(t.noteSuppressed("a"));
        assertTrue(t.noteSuppressed("b"));
        t.reset();
        assertFalse("reset: no alerted onset", t.suppresses(1_001));
        t.onReading(1, 200);
        assertEquals("first TRUE after reset is the onset", 200L, t.onsetCarMs);
        assertFalse(t.suppresses(10_000));
        assertTrue(t.markAlerted(20_000, "fp"));
        assertTrue(t.suppresses(20_001));
        assertTrue("a new onset counts again", t.noteSuppressed("a"));
    }

    /**
     * S2: crash A is open; the latch goes 0 on readings dated past the future tolerance, which the tracker skips but
     * the clear sees, so A closes CLEARED with the tracker still at 1. The CLEARED reset is then the only thing that
     * lets crash B (car time past those readings) alert.
     */
    @Test
    public void clearedByReadingsTrackerSkipped_resetLetsNextCrashAlert() throws Exception {
        EngineHarness e = start(crashRows());
        long last = talk(e, T0, 3, 1, 0);
        assertEquals(1, count(e, STOPPED));
        long ahead = T0 + 24 * H;
        for (int i = 0; i < 8; i++) e.feed(crash(ahead + i * 10 * S, 0, 0), last + LAG + (i + 1) * 10 * S);
        assertEquals("cleared by the 0s", Episode.Status.CLEARED, e.store.episodes(V, STOPPED).get(0).status);
        long b = ahead + H; // crash B, fresh, past the first alert's window
        talk(e, b, 3, 1, 0);
        assertEquals("crash B alerts", 2, e.store.notifiedCount(V, STOPPED));
    }

    /**
     * S2: crash_silent alerts the onset; crash_stopped opens un-notified (a stale record) inside that alert's window;
     * after the window a fresh stopped record would promote it, but the onset was already alerted.
     */
    @Test
    public void staleEpisodeOpenedInWindow_notPromotedAfterWindow() throws Exception {
        EngineHarness e = start(crashRows());
        e.feed(crash(T0, 1, 50), T0 + LAG); // crash at speed, then silence
        e.advanceTo(T0 + LAG + 30 * S);
        assertEquals(1, e.store.notifiedCount(V, SILENT));
        long staleCar = T0 + 6 * H;
        for (int i = 0; i < 3; i++) // stopped, 2 min old: opens un-notified on the third reading
            e.feed(crash(staleCar + i * 10 * S, 1, 0), staleCar + i * 10 * S + 2 * 60 * S);
        assertEquals(1, count(e, STOPPED));
        assertFalse(e.store.episodes(V, STOPPED).get(0).notified);
        e.advanceTo(EXPIRED_AT);
        assertEquals(Episode.Status.EXPIRED, e.store.episodes(V, SILENT).get(0).status);
        talk(e, T0 + LATER, 3, 1, 0); // fresh, stopped, crash_stopped still open (expires 12 h after its open)
        assertEquals(1, count(e, STOPPED));
        assertEquals("not promoted: the onset was alerted", 0, e.store.notifiedCount(V, STOPPED));
        assertTrue(e.engine.onsetSuppressed() > 0);
    }

    /**
     * S5 / review b6 c2 W2: a latch reading counts when ANY row of the group accepts it. With crash_silent's 1407
     * bounded to 0..0.5, crash_stopped still accepts the 1, so the tracker knows the onset and the stopped row's
     * later open for the same onset is suppressed (the intersection would see no reading and re-send the P0). Since
     * fix B14 the validator refuses such a row and the trackers take every 0 or 1; built past the validator
     * ({@link #latchBounded}), the onset is still known and suppressed.
     */
    @Test
    public void latchBounds_checkedAcrossEveryRowOfTheGroup() throws Exception {
        List<EventRule> rules = new ArrayList<>(EngineHarness.rules(new ArrayList<JsonNode>(crashRows()), catalog()));
        assertEquals(STOPPED, rules.get(0).eventId);
        for (int k = 0; k < rules.size(); k++)
            if (rules.get(k).eventId.equals(SILENT)) rules.set(k, latchBounded(rules.get(k), 0, 0.5, true));
        EngineHarness e = startRules(rules);
        talk(e, T0, 3, 1, 0);
        e.advanceTo(EXPIRED_AT);
        talk(e, T0 + LATER, 5, 1, 0);
        assertEquals("the stopped row's bounds accept the 1: same onset, suppressed", 1, count(e, STOPPED));
        assertTrue(e.engine.onsetSuppressed() > 0);
    }

    /**
     * Review b6 c2 W2 (the reviewer's probe): crash_silent's 1407 input has {@code valid_min} 0.5 (built past the
     * validator, which refuses it since fix B14) and comes first in the group. Crash A alerts and expires; the latch reads 0 three times (a short
     * reset, nothing open, no CLEARED); 20 h later crash B, stopped. crash_stopped accepts the 0s, so the tracker sees
     * the 0 → 1 edge and crash B alerts. Intersecting the bounds (or reading only the first row's) drops the 0s and
     * silences crash B.
     */
    @Test
    public void boundsUnion_narrowRowDoesNotHideZero_newCrashAlerts() throws Exception {
        EventRule silent = null, stopped = null;
        for (EventRule r : EngineHarness.rules(new ArrayList<JsonNode>(crashRows()), catalog())) {
            if (r.eventId.equals(SILENT)) silent = latchBounded(r, 0.5, 1, true);
            else stopped = r;
        }
        EngineHarness e = startRules(List.of(silent, stopped));
        talk(e, T0, 3, 1, 0);
        e.advanceTo(EXPIRED_AT);
        assertEquals(Episode.Status.EXPIRED, e.store.episodes(V, STOPPED).get(0).status);
        long t = T0 + LATER;
        talk(e, t, 3, 0, 0);            // short reset, under the 60 s clear hold
        talk(e, t + 20 * H, 3, 1, 0);   // crash B, stopped
        assertEquals("crash B alerts", 2, count(e, STOPPED));
        assertEquals(2, e.store.notifiedCount(V, STOPPED));
    }

    /**
     * Review b6 c2 S1: the per-row suppression record starts over on a new onset reached by a 0 → 1 edge (no
     * {@code reset()} in between). crash_stopped is suppressed on onset A, crash B alerts and expires, and the next
     * stopped open on onset B is counted again.
     */
    @Test
    public void newOnsetViaEdge_suppressedAgain_countedAgain() throws Exception {
        EngineHarness e = start(crashRows());
        talk(e, T0, 3, 1, 0);
        e.advanceTo(EXPIRED_AT);
        long t = T0 + LATER;
        long before = e.engine.onsetSuppressed();
        talk(e, t, 3, 1, 0);                    // onset A held: stopped suppressed
        assertEquals(1, count(e, STOPPED));
        assertEquals(before + 1, e.engine.onsetSuppressed());
        talk(e, t + H, 3, 0, 0);                // short reset, no CLEARED
        long b = t + 2 * H;
        long lastB = talk(e, b, 3, 1, 0);       // onset B by the 0 -> 1 edge: alerts
        assertEquals(2, e.store.notifiedCount(V, STOPPED));
        e.advanceTo(lastB + LAG + 12 * H + 10 * 60 * S);
        long beforeB = e.engine.onsetSuppressed();
        talk(e, lastB + 13 * H, 3, 1, 0);       // onset B held past its alert: stopped suppressed, counted again
        assertEquals(2, count(e, STOPPED));
        assertEquals("a new onset counts the row again", beforeB + 1, e.engine.onsetSuppressed());
    }

    /**
     * Review b6 c2 S2: the state TTL (7 days, OnCreateAndWrite) runs from the latest reading. A car that reports once
     * a day with the latch held for longer than the TTL keeps its tracker, so no P0 is re-sent.
     */
    @Test
    public void latchHeldPastStateTtl_readingsRefreshTracker_noNewEpisode() throws Exception {
        EngineHarness e = start(crashRows());
        crashThenKeyOff(e);
        long t = T0 + LATER;
        for (int d = 0; d <= 9; d++) talk(e, t + d * 24 * H, 1, 1, 0); // one reading a day, latch held
        long last = talk(e, t + 10 * 24 * H, 5, 1, 0);                  // stopped again, 11 days after the onset
        e.advanceTo(last + LAG + 31 * S);
        assertTrue(t + 10 * 24 * H - T0 > CriticalEventEngine.STATE_TTL_MS);
        assertEquals("no second crash_stopped", 1, count(e, STOPPED));
        assertEquals("no second crash_silent", 1, count(e, SILENT));
    }

    // ── validator ─────────────────────────────────────────────────────────────

    @Test
    public void validator_refusesNegativeAndOutOfIntRange() throws Exception {
        for (String bad : List.of("-1", "-1407", "2147483648", "4294968703", "99999999999999999999999")) {
            ObjectNode r = stoppedRow();
            r.set("once_per_onset_of", MAPPER.readTree(bad));
            EventRuleValidator.Result res = validate(r);
            assertEquals(bad, EventRuleValidator.EVENT_RULE_FIELD_INVALID, res.errorCode);
            assertTrue(bad + ": " + res.errorMessage, res.errorMessage.contains("integral signal id in 0.."));
        }
    }

    private static EventRuleValidator.Result validate(ObjectNode row) {
        return EventRuleValidator.validate(row, catalog());
    }

    private static ObjectNode stoppedRow() throws Exception {
        for (ObjectNode r : crashRows()) if (r.path("event_id").asText().equals(STOPPED)) return r;
        throw new AssertionError();
    }

    @Test
    public void validator_readsField_absentIsMinusOne() throws Exception {
        EventRuleValidator.Result r = validate(stoppedRow());
        assertTrue(r.errorCode + " " + r.errorMessage, r.isOk());
        assertEquals(1407, r.rule.oncePerOnsetOf);
        ObjectNode without = stoppedRow();
        without.remove("once_per_onset_of");
        assertEquals(-1, validate(without).rule.oncePerOnsetOf);
    }

    @Test
    public void validator_refusesNonIntegral() throws Exception {
        for (JsonNode bad : List.of(MAPPER.readTree("\"1407\""), MAPPER.readTree("1407.5"), MAPPER.readTree("true"))) {
            ObjectNode r = stoppedRow();
            r.set("once_per_onset_of", bad);
            assertEquals(String.valueOf(bad), EventRuleValidator.EVENT_RULE_FIELD_INVALID, validate(r).errorCode);
        }
    }

    @Test
    public void validator_refusesSignalNotABoolInput() throws Exception {
        ObjectNode notInput = stoppedRow();
        notInput.put("once_per_onset_of", 1401);
        assertEquals(EventRuleValidator.EVENT_RULE_FIELD_INVALID, validate(notInput).errorCode);
        ObjectNode notBool = stoppedRow();
        notBool.put("once_per_onset_of", 66); // an input, but km/h
        assertEquals(EventRuleValidator.EVENT_RULE_FIELD_INVALID, validate(notBool).errorCode);
    }

    @Test
    public void validator_refusesTemplatedAlertGroup() throws Exception {
        ObjectNode r = stoppedRow();
        r.put("alert_group", "crash:{label}");
        r.remove("condition");
        r.set("any_of", MAPPER.readTree("[{\"label\":\"X\",\"condition\":\"signal(1407) == 1 AND signal(66) < 3.2\"}]"));
        assertEquals(EventRuleValidator.EVENT_RULE_FIELD_INVALID, validate(r).errorCode);
        assertTrue(validate(r).errorMessage, validate(r).errorMessage.contains("literal alert_group"));
    }

    // ── fix B9 (review b6 c3 W1): out-of-order 0s ─────────────────────────────

    /**
     * Feeds crash B's first 1s, then a reset's 0s dated {@code zeroCarMs} (older, delivered late), then more 1s.
     * {@code laterLagMs} is how far behind car time the later 1s arrive: the reviewer's probe used about 120 s
     * (stale, past {@link CriticalEventEngine#FRESHNESS_CUTOFF_MS}); {@link #LAG} keeps them fresh.
     */
    private static void crashBThenLateZeros(EngineHarness e, long b, long zeroCarMs, long laterLagMs) throws Exception {
        long pt = b + LAG;
        for (int i = 0; i < 3; i++) e.feed(crash(b + i * 10 * S, 1, 0), pt + i * 10 * S);
        for (int i = 0; i < 3; i++) e.feed(crash(zeroCarMs + i * 10 * S, 0, 0), pt + 21 * S + i * S);
        for (int i = 3; i < 6; i++) e.feed(crash(b + i * 10 * S, 1, 0), b + i * 10 * S + laterLagMs);
    }

    /**
     * W1: crash A alerted and expired with the latch held. The latch reset (0s at car time t) and crash B (1s at
     * t + 2 h, stopped) are delivered B first. The late 0s postdate A's onset, so B is a new onset and its next
     * (fresh) TRUE evaluation alerts: 2 notified, as in the control without the field.
     */
    @Test
    public void outOfOrderResetZeros_afterCrashB_crashBAlerts() throws Exception {
        EngineHarness e = start(crashRows());
        talk(e, T0, 3, 1, 0);
        e.advanceTo(EXPIRED_AT);
        long t = T0 + LATER;
        crashBThenLateZeros(e, t + 2 * H, t, LAG);
        assertEquals("crash B alerts", 2, count(e, STOPPED));
        assertEquals(2, e.store.notifiedCount(V, STOPPED));
    }

    /**
     * The reviewer's exact probe feed: the 1s after the late 0s arrive about 120 s behind car time (stale). Crash B
     * is no longer taken for A's onset, and since T7.1c (decision 157) the late 0s re-run crash_stopped's suppressed
     * match, fresh at the re-run (judged then, review t71cd c1 W1): B notifies once, as the control does, and the
     * stale later readings add
     * nothing. (Before T7.1c B opened unnotified on the stale readings.)
     */
    @Test
    public void outOfOrderResetZeros_reviewerProbeFeed_crashBNotSuppressed() throws Exception {
        EngineHarness e = start(crashRows());
        talk(e, T0, 3, 1, 0);
        e.advanceTo(EXPIRED_AT);
        long t = T0 + LATER;
        crashBThenLateZeros(e, t + 2 * H, t, 120 * S + LAG);
        assertEquals("crash B opens: not taken for A's onset", 2, count(e, STOPPED));
        assertTrue("re-run on the late 0s: notified once", e.store.episodes(V, STOPPED).get(1).notified);
        assertEquals(2, e.store.notifiedCount(V, STOPPED));
    }

    /** Control for the probe: the same feed without the field gives the same 2 notified. */
    @Test
    public void outOfOrderResetZeros_control_noField() throws Exception {
        List<ObjectNode> rows = crashRows();
        for (ObjectNode r : rows) r.remove("once_per_onset_of");
        EngineHarness e = start(rows);
        talk(e, T0, 3, 1, 0);
        e.advanceTo(EXPIRED_AT);
        long t = T0 + LATER;
        crashBThenLateZeros(e, t + 2 * H, t, LAG);
        assertEquals(2, count(e, STOPPED));
        assertEquals(2, e.store.notifiedCount(V, STOPPED));
    }

    /** A late 0 dated BEFORE the alerted onset proves nothing about the latch after it: still suppressed. */
    @Test
    public void lateZeroDatedBeforeAlertedOnset_stillSuppressed() throws Exception {
        EngineHarness e = start(crashRows());
        talk(e, T0, 3, 1, 0);
        e.advanceTo(EXPIRED_AT);
        crashBThenLateZeros(e, T0 + LATER, T0 - H, LAG);
        assertEquals("same onset: no second crash_stopped", 1, count(e, STOPPED));
        assertEquals(1, e.store.notifiedCount(V, STOPPED));
        assertTrue(e.engine.onsetSuppressed() > 0);
    }

    /** Latch held past expiry, no 0 at all, and out-of-order 1s mixed in: they never make an onset. Still suppressed. */
    @Test
    public void heldLatchPastExpiry_noZero_outOfOrderOnes_stillSuppressed() throws Exception {
        EngineHarness e = start(crashRows());
        talk(e, T0, 3, 1, 0);
        e.advanceTo(EXPIRED_AT);
        int silentBefore = count(e, SILENT);
        long b = T0 + LATER;
        long pt = b + LAG;
        for (int i = 0; i < 3; i++) e.feed(crash(b + i * 10 * S, 1, 0), pt + i * 10 * S);
        for (int i = 0; i < 3; i++) e.feed(crash(b - H + i * 10 * S, 1, 0), pt + 21 * S + i * S); // late 1s
        long last = b;
        for (int i = 3; i < 6; i++) {
            last = b + i * 10 * S;
            e.feed(crash(last, 1, 0), last + LAG);
        }
        e.advanceTo(last + LAG + 31 * S);
        assertEquals("no second crash_stopped", 1, count(e, STOPPED));
        assertEquals("no second crash_silent", silentBefore, count(e, SILENT));
        assertEquals(1, e.store.notifiedCount(V, STOPPED));
        assertTrue(e.engine.onsetSuppressed() > 0);
    }

    /**
     * Review b6 c4 S1 (the reviewer's probe): crash B becomes a new onset through the late 0s and alerts; the latch is
     * then held past B's own expiry and the car stops again. B's alert fixed the window for B's onset, so nothing
     * re-sends the P0 12 h later: exactly 2 notified overall. Without the late-0 onset move the {@code maxZeroCarMs}
     * term alone lets B alert, but B keeps A's onset value, {@code markAlerted} never re-windows, and B re-sends.
     */
    @Test
    public void crashBViaLateZero_heldPastItsExpiry_noReAlert() throws Exception {
        EngineHarness e = start(crashRows());
        talk(e, T0, 3, 1, 0);
        e.advanceTo(EXPIRED_AT);
        long t = T0 + LATER;
        long b = t + 2 * H;
        crashBThenLateZeros(e, b, t, LAG);
        assertEquals("crash B alerts", 2, e.store.notifiedCount(V, STOPPED));
        e.advanceTo(b + LAG + 12 * H + 10 * 60 * S);
        for (InMemoryEpisodeStore.Stored ep : e.store.episodes(V, STOPPED))
            assertEquals(Episode.Status.EXPIRED, ep.status);
        long heldCar = b + 13 * H;
        long last = talk(e, heldCar, 5, 1, 0); // B's latch still held, car stopped again
        e.advanceTo(last + LAG + 31 * S);
        assertEquals("no 12 h re-send of crash B", 2,
                e.store.notifiedCount(V, STOPPED) + e.store.notifiedCount(V, SILENT));
        assertTrue(e.engine.onsetSuppressed() > 0);
    }

    // ── T7.1c (decision 157): a late 0 re-runs the moved onset's suppressed matches ───────────────────────────

    private interface Feed {
        void run(EngineHarness e) throws Exception;
    }

    /** Crash A (stopped), alerted and expired with the latch held. */
    private static void crashAExpired(EngineHarness e) throws Exception {
        long last = talk(e, T0, 3, 1, 0);
        e.advanceTo(last + LAG + 30 * S); // crash_silent opens in crash_stopped's window
        e.advanceTo(EXPIRED_AT);
    }

    /**
     * Crash B: three fresh 1s at {@code b} (speed {@code speed}), then the reset's 0s dated {@code zeroCarMs}
     * (older), the first arriving {@code zeroDelayMs} after B's last 1, then nothing for 3 h (the car goes silent).
     * Processing time moves in 1 s steps throughout (review t71cd c1 S1), so every timer fires with {@code now} at
     * its own time, as in production, not after one jump.
     */
    private static void crashBThenLateZerosThenSilence(EngineHarness e, long b, double speed, long zeroCarMs,
                                                        long zeroDelayMs) throws Exception {
        long lastPt = b + 20 * S + LAG;
        for (int i = 0; i < 3; i++) e.feed(crash(b + i * 10 * S, 1, speed), b + i * 10 * S + LAG);
        stepTo(e, lastPt, lastPt + zeroDelayMs);
        for (int i = 0; i < 3; i++) e.feed(crash(zeroCarMs + i * 10 * S, 0, speed), lastPt + zeroDelayMs + i * S);
        stepTo(e, lastPt + zeroDelayMs + 2 * S, lastPt + zeroDelayMs + 3 * H);
    }

    /** Advances processing time from {@code fromMs} to {@code toMs} in 1 s steps (the last step lands on it). */
    private static void stepTo(EngineHarness e, long fromMs, long toMs) throws Exception {
        for (long t = fromMs + S; t < toMs; t += S) e.advanceTo(t);
        e.advanceTo(toMs);
    }

    /** {notified crash_stopped, notified crash_silent} after {@code feed} on {@code rows}. */
    private int[] notified(List<ObjectNode> rows, Feed feed) throws Exception {
        EngineHarness e = start(rows);
        feed.run(e);
        return new int[] {e.store.notifiedCount(V, STOPPED), e.store.notifiedCount(V, SILENT)};
    }

    private static List<ObjectNode> withoutField() throws Exception {
        List<ObjectNode> rows = crashRows();
        for (ObjectNode r : rows) r.remove("once_per_onset_of");
        return rows;
    }

    /**
     * Review b6 c4 W1 probe 1: the reset's 0s arrive 1 s after crash B's last 1, then nothing. crash_stopped was
     * suppressed on B's 1s; the late 0s move the onset and re-run it, fresh at the re-run: B's crash_stopped notifies
     * once. The 0 records re-arm crash_silent at B's last 1, and with processing time stepped (review t71cd c1 S1)
     * it fires 30 s after the last of them, fresh, and notifies B too. The control without the field gives the same
     * 2 and 2. (Before S1 the test jumped 3 h in one step, so that fire was judged stale: a harness artifact.)
     */
    @Test
    public void t71c_lateZerosOneSecondAfterB_thenSilence_crashBNotifiesOnce() throws Exception {
        long b = T0 + LATER + 2 * H;
        Feed feed = e -> {
            crashAExpired(e);
            crashBThenLateZerosThenSilence(e, b, 0, T0 + LATER, S);
        };
        int[] got = notified(crashRows(), feed);
        assertArrayEquals("same as the control without the field", notified(withoutField(), feed), got);
        assertEquals("crash B's crash_stopped notifies once", 2, got[0]);
        assertEquals("crash A's and crash B's crash_silent", 2, got[1]);
    }

    /**
     * Probe 2: the 0s arrive 60 s after B's last 1, so crash_silent's absence fired (at 30 s) while B was still
     * suppressed. The late 0s re-run both. crash_stopped's match (B's last 1) is 60.5 s old at the re-run, past
     * {@link CriticalEventEngine#FRESHNESS_CUTOFF_MS}: freshness is judged at the re-run (review t71cd c1 W1), so it
     * opens unnotified and counts stale. crash_silent's completed absence is 30.5 s old: fresh, it notifies B. The
     * control notifies crash_stopped too (it was never suppressed), so here the rows differ from it by that one.
     */
    @Test
    public void t71c_lateZerosSixtySecondsAfterB_absenceFiredWhileSuppressed_crashBNotifies() throws Exception {
        long b = T0 + LATER + 2 * H;
        Feed feed = e -> {
            crashAExpired(e);
            crashBThenLateZerosThenSilence(e, b, 0, T0 + LATER, 60 * S);
        };
        assertArrayEquals("control", new int[] {2, 2}, notified(withoutField(), feed));
        EngineHarness e = start(crashRows());
        feed.run(e);
        assertEquals("crash B's crash_stopped opens", 2, count(e, STOPPED));
        assertFalse("stale at the re-run: unnotified", e.store.episodes(V, STOPPED).get(1).notified);
        assertEquals(1, e.store.notifiedCount(V, STOPPED));
        assertEquals("crash B alerted by crash_silent", 2, e.store.notifiedCount(V, SILENT));
    }

    /**
     * Crash B at speed (only crash_silent can match): its absence fires while suppressed, the 0s arrive 60 s after.
     * Only the absence re-fire alerts B.
     */
    @Test
    public void t71c_crashBAtSpeed_absenceFiredWhileSuppressed_lateZerosReFireIt() throws Exception {
        long b = T0 + LATER + 2 * H;
        Feed feed = e -> {
            crashAExpired(e);
            crashBThenLateZerosThenSilence(e, b, 50, T0 + LATER, 60 * S);
        };
        int[] got = notified(crashRows(), feed);
        assertArrayEquals("same as the control without the field", notified(withoutField(), feed), got);
        assertEquals("crash A only", 1, got[0]);
        assertEquals("crash A's and crash B's crash_silent", 2, got[1]);
    }

    /**
     * Probe 1, then B's latch held past B's own expiry and the car stops and goes silent again: the re-run marked
     * B's onset alerted, so nothing re-sends.
     */
    @Test
    public void t71c_crashBViaReRun_heldPastItsExpiry_noReAlert() throws Exception {
        EngineHarness e = start(crashRows());
        crashAExpired(e);
        long b = T0 + LATER + 2 * H;
        crashBThenLateZerosThenSilence(e, b, 0, T0 + LATER, S);
        int before = e.store.notifiedCount(V, STOPPED) + e.store.notifiedCount(V, SILENT);
        assertEquals("crash B alerted", 2, e.store.notifiedCount(V, STOPPED));
        e.advanceTo(b + 12 * H + 10 * 60 * S);
        long last = talk(e, b + 13 * H, 5, 1, 0);
        e.advanceTo(last + LAG + 31 * S);
        assertEquals("no 12 h re-send of crash B", before,
                e.store.notifiedCount(V, STOPPED) + e.store.notifiedCount(V, SILENT));
        assertTrue(e.engine.onsetSuppressed() > 0);
    }

    /** A late 0 dated before the alerted onset moves nothing, so nothing re-runs: B (A's held latch) stays silent. */
    @Test
    public void t71c_lateZeroBeforeAlertedOnset_thenSilence_stillSuppressed() throws Exception {
        EngineHarness e = start(crashRows());
        crashAExpired(e);
        int silentBefore = e.store.notifiedCount(V, SILENT);
        crashBThenLateZerosThenSilence(e, T0 + LATER, 0, T0 - H, 60 * S);
        assertEquals(1, e.store.notifiedCount(V, STOPPED));
        assertEquals(silentBefore, e.store.notifiedCount(V, SILENT));
        assertEquals("one count per row", 2, e.engine.onsetSuppressed());
    }

    /**
     * Review t71cd c1 W1 (probe A): crash A alerted and expired; crash B's 1s (stopped) are suppressed; the reset's
     * 0s arrive 6 h after B. The re-run judges freshness at the re-run, as every other path does: crash_stopped's
     * match is 6 h old, so B's crash_stopped opens unnotified and counts stale; crash_silent's completed absence is
     * as old, so it counts stale and opens nothing (AbsenceTracker.onTimer's STALE check). Before W1 the re-run
     * reused the verdict judged at suppression (fresh) and B notified with its car time 6 h old.
     */
    @Test
    public void t71c_lateZerosSixHoursAfterB_reRunJudgedStaleNow_opensUnnotified() throws Exception {
        long b = T0 + LATER + 2 * H;
        EngineHarness e = start(crashRows());
        crashAExpired(e);
        long lastPt = b + 20 * S + LAG;
        for (int i = 0; i < 3; i++) e.feed(crash(b + i * 10 * S, 1, 0), b + i * 10 * S + LAG);
        stepTo(e, lastPt, lastPt + 6 * H - S);
        long staleBefore = e.engine.staleMatches();
        for (int i = 0; i < 3; i++) e.feed(crash(T0 + LATER + i * 10 * S, 0, 0), lastPt + 6 * H + i * S);
        stepTo(e, lastPt + 6 * H + 2 * S, lastPt + 6 * H + 3 * H);
        assertEquals("crash B's crash_stopped opens", 2, count(e, STOPPED));
        assertFalse("stale at the re-run: unnotified", e.store.episodes(V, STOPPED).get(1).notified);
        assertEquals(1, e.store.notifiedCount(V, STOPPED));
        assertEquals("crash A's crash_silent only", 1, e.store.notifiedCount(V, SILENT));
        // crash_stopped's re-run, crash_silent's re-run, and crash_silent re-armed by the 0 records at B's last 1,
        // whose timer 30 s later is as stale (AbsenceTracker.onTimer)
        assertEquals("every late match counted stale", staleBefore + 3, e.engine.staleMatches());
    }

    /**
     * Decision 157's probe with W1: the 0s 1 s after B. The re-run is fresh at the re-run, so B's crash_stopped
     * still notifies exactly once (no second notify from the later crash_silent either: one per row).
     */
    @Test
    public void t71c_lateZerosOneSecondAfterB_freshAtReRun_notifiesOnce() throws Exception {
        long b = T0 + LATER + 2 * H;
        EngineHarness e = start(crashRows());
        crashAExpired(e);
        crashBThenLateZerosThenSilence(e, b, 0, T0 + LATER, S);
        assertEquals(2, count(e, STOPPED));
        assertTrue("fresh at the re-run: notified", e.store.episodes(V, STOPPED).get(1).notified);
        assertEquals("once", 2, e.store.notifiedCount(V, STOPPED));
    }

    /**
     * Review t71cd c1 W2 (probe B), pinned as today's behaviour: decision 173 records it as residue inside decision
     * 157's PO-accepted class. Crash A alerted and expired; B's 1s (stopped, fresh) are suppressed; B's own reset 0s
     * arrive in order; then A's reset 0s arrive late, dated between A and B. The latch already reads 0, so the late
     * 0 moves no onset and nothing re-runs (a re-run couldn't match anyway: the latch reads 0). Crash B is lost: A
     * notified, B not. The control without the field notifies B.
     */
    @Test
    public void t71c_residue_crashBLost_ownResetBeforeLateZero() throws Exception {
        long b = T0 + LATER + 2 * H;
        Feed feed = ee -> {
            crashAExpired(ee);
            for (int i = 0; i < 3; i++) ee.feed(crash(b + i * 10 * S, 1, 0), b + i * 10 * S + LAG);
            for (int i = 3; i < 6; i++) ee.feed(crash(b + i * 10 * S, 0, 0), b + i * 10 * S + LAG);
            long pt = b + 60 * S;
            for (int i = 0; i < 3; i++) ee.feed(crash(T0 + LATER + i * 10 * S, 0, 0), pt + i * S);
            stepTo(ee, pt + 2 * S, pt + 3 * H);
        };
        assertEquals("control: B notifies", 2, notified(withoutField(), feed)[0]);
        EngineHarness e = start(crashRows());
        feed.run(e);
        assertEquals("crash A only: B lost (decision 173)", 1, e.store.notifiedCount(V, STOPPED));
        assertEquals(1, count(e, STOPPED));
    }

    /**
     * Review t71cd c1 S2 (probe H, engine level): the "after the latest 0" filter of {@link OnsetTracker#takeRefires}.
     * Crash A alerted and expired; A's held latch reports at speed and goes silent, so crash_silent fires while
     * suppressed (its match: A's held reading). Crash B's 1s (at speed, in order) follow, then a late 0 dated between
     * A's held readings and B, arriving while A's held match is still fresh. The filter drops A's held match (dated
     * before the 0); B's own silence then opens the second crash_silent at B's car time. Without the filter the late
     * 0 re-fires A's held match instead, notified, at A's car time. Asserts {@code openedAtCarMs}, not the count:
     * both notify 2.
     */
    @Test
    public void t71c_lateZeroFilter_secondSilentIsCrashBs() throws Exception {
        EngineHarness e = start(crashRows());
        crashAExpired(e);
        long h = T0 + LATER;
        long lastHeld = talk(e, h, 3, 1, 50);                  // A's latch held, moving
        stepTo(e, lastHeld + LAG, lastHeld + LAG + 32 * S);    // silent 30 s: crash_silent suppressed
        assertEquals(1, count(e, SILENT));
        long b = lastHeld + 35 * S;
        long lastB = b;
        for (int i = 0; i < 3; i++) {
            lastB = b + i * 10 * S;
            e.feed(crash(lastB, 1, 50), lastB + LAG);          // crash B at speed, in order
        }
        e.feed(crash(lastHeld + 5 * S, 0, 50), lastB + LAG + S); // late 0 between A's held and B
        stepTo(e, lastB + LAG + S, lastB + LAG + 10 * 60 * S);
        assertEquals(2, count(e, SILENT));
        InMemoryEpisodeStore.Stored second = e.store.episodes(V, SILENT).get(1);
        assertTrue(second.notified);
        assertEquals("crash B's silence, not A's held reading", lastB + 30 * S, second.opened.openedAtCarMs);
    }

    /** Review t71cd c1 S3: {@code postTriggerCollectionDuration} must be an integer in [0, the longest cloud window]. */
    @Test
    public void carTriggerSampleBounds_refusesPostTriggerOutsideZeroToLongestCloudWindow() throws Exception {
        String vib = "critical_event.wheel_vibration_severe";
        java.util.function.Function<JsonNode, java.util.Map<Integer, Integer>> bounds = p -> {
            try {
                List<JsonNode> rows = CriticalEventEngineCarTriggerTest.fixtureRows(vib);
                ObjectNode car = (ObjectNode) rows.get(0).get("car_form");
                if (p == null) car.remove("postTriggerCollectionDuration");
                else car.set("postTriggerCollectionDuration", p);
                return CriticalEventEngine.carTriggerSampleBounds(
                        EngineHarness.rules(rows, CriticalEventEngineCarTriggerTest.catalog()).get(0));
            } catch (Exception ex) {
                throw new RuntimeException(ex);
            }
        };
        EventRule rule = EngineHarness.rules(CriticalEventEngineCarTriggerTest.fixtureRows(vib),
                CriticalEventEngineCarTriggerTest.catalog()).get(0);
        long w = CriticalEventEngine.carTriggerLongestCloudWindowMs(rule);
        assertEquals("vibration's W (decision 172)", 10_000L, w);
        com.fasterxml.jackson.databind.node.JsonNodeFactory f = com.fasterxml.jackson.databind.node.JsonNodeFactory.instance;
        assertNotNull("absent", bounds.apply(null));
        assertNotNull("0", bounds.apply(f.numberNode(0L)));
        assertNotNull("W", bounds.apply(f.numberNode(w)));
        assertNull("W + 1", bounds.apply(f.numberNode(w + 1)));
        assertNull("-1", bounds.apply(f.numberNode(-1L)));
        assertNull("Long.MAX_VALUE (no overflow)", bounds.apply(f.numberNode(Long.MAX_VALUE)));
        // 2^64 + 5000: past the long range, and asLong() would truncate it to 5000, inside [0, W]
        assertNull("past the long range", bounds.apply(f.numberNode(
                java.math.BigInteger.ONE.shiftLeft(64).add(java.math.BigInteger.valueOf(5_000)))));
        assertNull("not integral", bounds.apply(f.numberNode(1.5)));
        assertNull("text", bounds.apply(f.textNode("5000")));
    }

    /** Tracker level: recorded matches, the late-0 filter, and one take only. */
    @Test
    public void tracker_suppressedMatches_takenOnceOnLateZeroMove() {
        OnsetTracker t = new OnsetTracker();
        t.onReading(1, 1_000);
        t.markAlerted(10, "fp");
        t.onReading(1, 5_000);
        t.onReading(1, 9_000);
        assertTrue(t.suppresses(11));
        assertTrue(t.noteSuppressed("a"));
        assertTrue(t.noteSuppressedMatch("a", 5_000, true));
        assertFalse("an in-order match isn't replaced by an out-of-order one", t.noteSuppressedMatch("a", 9_000, false));
        assertTrue(t.noteSuppressed("b"));
        assertTrue(t.noteSuppressedMatch("b", 3_000, true));
        assertFalse("separators refused", t.noteSuppressedMatch("x|y", 9_000, true));
        long before = t.onsetCarMs;
        assertTrue(t.takeRefires(before).isEmpty()); // onset not moved
        assertTrue(t.onReading(0, 4_000)); // late 0 after the onset
        List<OnsetTracker.Refire> r = t.takeRefires(before);
        assertEquals("only the match dated after the 0", 1, r.size());
        assertEquals("a", r.get(0).eventId);
        assertEquals(5_000L, r.get(0).matchCarMs);
        assertTrue(r.get(0).inOrder);
        assertEquals("", t.suppressedMatches);
        assertTrue("taken once", t.takeRefires(before).isEmpty());
    }

    /** Tracker level: the late-0 rule and its car-time bound. */
    @Test
    public void tracker_lateZero_newOnsetOnlyWhenAfterOnset() {
        OnsetTracker t = new OnsetTracker();
        assertTrue(t.onReading(1, 1_000));
        assertTrue(t.markAlerted(10, "fp"));
        assertTrue(t.onReading(1, 5_000));
        assertTrue(t.suppresses(11));
        assertFalse("an out-of-order 1 never moves the onset", t.onReading(1, 3_000));
        assertTrue(t.suppresses(11));
        assertTrue("a late 0 before the onset is recorded", t.onReading(0, 500));
        assertEquals(1_000L, t.onsetCarMs);
        assertTrue("still suppressed", t.suppresses(11));
        assertTrue(t.onReading(0, 2_000));
        assertEquals("a late 0 after the onset: new onset at the latest 1", 5_000L, t.onsetCarMs);
        assertFalse(t.suppresses(11));
        assertTrue(t.markAlerted(20, "fp"));
        assertTrue("the new onset is suppressed after its own alert", t.suppresses(21));
        assertFalse("an older 0 than one already seen changes nothing", t.onReading(0, 1_500));
        assertTrue(t.suppresses(21));
    }

    // ── fix B11 (security g6 c2 W1, S1) ───────────────────────────────────────

    /**
     * W1 (the reviewer's probe): a P3 sibling in the crash group with the same field and a 1 s window. The key is
     * inconsistent (severity and max_open_ms differ), so all 3 rows lose onset suppression: both P0 rows notify and
     * the 3 rows are counted in EventRulesRefused.
     */
    @Test
    public void inconsistentOnsetKey_siblingP3ShortWindow_bothP0RowsNotify_rowsCounted() throws Exception {
        List<ObjectNode> rows = crashRows();
        ObjectNode moving = null;
        for (ObjectNode r : rows) if (r.path("event_id").asText().equals(STOPPED)) moving = r.deepCopy();
        moving.put("event_id", "critical_event.crash_moving_info");
        moving.put("severity_hint", "P3");
        moving.put("alert_code", "EVT_INFO_X");
        moving.put("condition", "signal(1407) == 1");
        ((ObjectNode) moving.get("clear")).put("max_open_ms", 1000);
        rows.add(0, moving);
        EngineHarness e = start(rows);
        // crash at 50 km/h, readings every 2 s for 10 s; then stopped for 30 s; then silence
        for (int i = 0; i < 5; i++) { long t = T0 + i * 2 * S; e.feed(crash(t, 1, 50), t + LAG); }
        for (int i = 5; i < 20; i++) { long t = T0 + i * 2 * S; e.feed(crash(t, 1, 0), t + LAG); }
        e.advanceTo(T0 + 19 * 2 * S + LAG + 40 * S);
        assertEquals("crash_stopped notifies", 1, e.store.notifiedCount(V, STOPPED));
        assertEquals("crash_silent notifies", 1, e.store.notifiedCount(V, SILENT));
        assertEquals(0L, e.engine.onsetSuppressed());
        assertEquals("the 3 rows of the inconsistent key are counted", 3L, e.engine.eventRulesRefused());
    }

    /** The two crash rows alone agree on severity and window: the key stays consistent, nothing counted. */
    @Test
    public void consistentOnsetKey_crashRowsAlone_notCounted_fieldKept() throws Exception {
        SignalCatalog cat = catalog();
        List<EventRule> rules = EngineHarness.rules(new ArrayList<JsonNode>(crashRows()), cat);
        RuleSource.Snapshot snap = new RuleSource.Snapshot(rules, cat, 0, 1L);
        assertEquals(0, snap.refusedCount);
        for (EventRule r : snap.rules) assertEquals(1407, r.oncePerOnsetOf);
        EngineHarness e = start(crashRows());
        talk(e, T0, 3, 1, 0);
        assertEquals(0L, e.engine.eventRulesRefused());
    }

    /**
     * S1: crash A alerted and expired with the latch held; the reset's only 0 is in a rate-limited record (500 ms
     * after a 1), then crash B. The 0 still reaches the tracker, so B is a new onset and notifies.
     */
    @Test
    public void resetZeroOnlyInRateLimitedRecord_crashBNotifies() throws Exception {
        EngineHarness e = start(crashRows());
        talk(e, T0, 3, 1, 0);
        assertEquals(1, e.store.notifiedCount(V, STOPPED));
        e.advanceTo(EXPIRED_AT);
        long b = T0 + LATER;
        e.feed(crash(b, 1, 0), b + LAG);
        e.feed(crash(b + 500, 0, 0), b + 500 + LAG); // rate-limited: < 1 s after the newest
        talk(e, b + 10 * S, 5, 1, 0); // crash B, stopped
        assertEquals("crash B notifies", 2, e.store.notifiedCount(V, STOPPED));
    }

    // ── security g6 c3 W1: tracker state across snapshot changes ──────────────

    /** A P3 row of the crash group on the same latch, {@code condition} as given, 1 s window. */
    private static ObjectNode infoRow(String condition) throws Exception {
        ObjectNode info = null;
        for (ObjectNode r : crashRows()) if (r.path("event_id").asText().equals(STOPPED)) info = r.deepCopy();
        info.put("event_id", "critical_event.crash_moving_info");
        info.put("severity_hint", "P3");
        info.put("alert_code", "EVT_INFO_X");
        info.put("condition", condition);
        ((ObjectNode) info.get("clear")).put("max_open_ms", 1000);
        return info;
    }

    private static void setRows(EngineHarness e, List<ObjectNode> rows) {
        SignalCatalog cat = catalog();
        FixedRuleSource.set(e.id, cat, EngineHarness.rules(new ArrayList<JsonNode>(rows), cat));
    }

    /**
     * Probe 1: a P3 row alerts the onset in snapshot 1 (P0 rows disabled); snapshot 2 enables the P0 rows and
     * disables the P3 row. Each snapshot is consistent, but the mark was made under another fingerprint, so the car
     * stopping with the latch held notifies both P0 rows.
     */
    @Test
    public void lowerSeverityAlertedInEarlierSnapshot_p0RowsEnabledLater_bothP0RowsNotify() throws Exception {
        ObjectNode info = infoRow("signal(1407) == 1");
        List<ObjectNode> snap1 = new ArrayList<>();
        for (ObjectNode r : crashRows()) { ObjectNode d = r.deepCopy(); d.put("enabled", false); snap1.add(d); }
        snap1.add(info);
        EngineHarness e = start(snap1);
        for (int i = 0; i < 5; i++) { long t = T0 + i * 2 * S; e.feed(crash(t, 1, 50), t + LAG); }
        assertEquals(1, e.store.notifiedCount(V, "critical_event.crash_moving_info"));
        List<ObjectNode> snap2 = new ArrayList<>(crashRows());
        ObjectNode infoOff = info.deepCopy();
        infoOff.put("enabled", false);
        snap2.add(infoOff);
        setRows(e, snap2);
        for (int i = 5; i < 20; i++) { long t = T0 + i * 2 * S; e.feed(crash(t, 1, 0), t + LAG); }
        e.advanceTo(T0 + 19 * 2 * S + LAG + 40 * S);
        assertEquals("crash_stopped notifies", 1, e.store.notifiedCount(V, STOPPED));
        assertEquals("crash_silent notifies", 1, e.store.notifiedCount(V, SILENT));
    }

    /**
     * Probe 2: crash A alerts; a P3 sibling makes the key inconsistent while the latch resets (90 s of 0s); the
     * sibling is removed; crash B. The tracker saw the reset (suppression off doesn't blind it), so B's P0 rows
     * notify.
     */
    @Test
    public void latchResetDuringInconsistentWindow_crashBNotifies() throws Exception {
        EngineHarness e = start(crashRows());
        talk(e, T0, 3, 1, 0); // crash A
        assertEquals(1, e.store.notifiedCount(V, STOPPED));
        List<ObjectNode> mixed = new ArrayList<>(crashRows());
        mixed.add(infoRow("signal(1407) == 1 AND signal(66) > 200"));
        setRows(e, mixed); // inconsistent
        talk(e, T0 + 5 * 60 * S, 10, 0, 0); // latch reset
        setRows(e, crashRows()); // consistent again
        e.advanceTo(EXPIRED_AT);
        long last = talk(e, T0 + LATER, 5, 1, 0); // crash B, stopped
        e.advanceTo(last + LAG + 40 * S);
        assertEquals("crash B's crash_stopped notifies", 2, e.store.notifiedCount(V, STOPPED));
        assertEquals("crash B's crash_silent notifies", 1, e.store.notifiedCount(V, SILENT));
    }

    /**
     * Gap: the crash rows are disabled while the latch resets, then re-enabled unchanged. Disabled rows still feed the
     * tracker (security g6 c4 W1), so it saw the reset and crash B notifies.
     */
    @Test
    public void latchResetWhileRowsDisabled_reEnabledSameConfig_crashBNotifies() throws Exception {
        EngineHarness e = start(crashRows());
        talk(e, T0, 3, 1, 0); // crash A
        assertEquals(1, e.store.notifiedCount(V, STOPPED));
        List<ObjectNode> off = new ArrayList<>();
        for (ObjectNode r : crashRows()) { ObjectNode d = r.deepCopy(); d.put("enabled", false); off.add(d); }
        setRows(e, off);
        talk(e, T0 + 5 * 60 * S, 10, 0, 0); // latch reset, seen through the disabled rows
        setRows(e, crashRows());
        e.advanceTo(EXPIRED_AT);
        long last = talk(e, T0 + LATER, 5, 1, 0); // crash B
        e.advanceTo(last + LAG + 40 * S);
        assertEquals("crash B's crash_stopped notifies", 2, e.store.notifiedCount(V, STOPPED));
    }

    /**
     * Probe 1 across a restore: the P3 row alerts, the job is checkpointed, and it restarts with the P0 rows enabled
     * instead. The P3 mark was made under another fingerprint (persisted in the tracker), so it doesn't suppress: the
     * car stopping with the latch held notifies crash_stopped.
     */
    @Test
    public void lowerSeverityAlerted_restoredWithP0Rows_crashStoppedNotifies() throws Exception {
        ObjectNode info = infoRow("signal(1407) == 1");
        List<ObjectNode> snap1 = new ArrayList<>();
        for (ObjectNode r : crashRows()) { ObjectNode d = r.deepCopy(); d.put("enabled", false); snap1.add(d); }
        snap1.add(info);
        EngineHarness e = start(snap1);
        long t = T0;
        for (int i = 0; i < 5; i++) { t = T0 + i * 2 * S; e.feed(crash(t, 1, 50), t + LAG); }
        assertEquals(1, e.store.notifiedCount(V, "critical_event.crash_moving_info"));
        long pt = t + LAG + 10 * S;
        e.advanceTo(pt);
        OperatorSubtaskState cp = e.h.snapshot(1L, pt);
        e.h.close();
        e.h = null;
        List<ObjectNode> snap2 = new ArrayList<>(crashRows());
        ObjectNode infoOff = info.deepCopy();
        infoOff.put("enabled", false);
        snap2.add(infoOff);
        setRows(e, snap2);

        CriticalEventEngine engine2 = new CriticalEventEngine(FixedRuleSource.ref(e.id),
                InMemoryEpisodeStore.factory(e.id), v -> null);
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h2 = new KeyedOneInputStreamOperatorTestHarness<>(
                new KeyedProcessOperator<>(engine2), CriticalEventEngine.VEHICLE_ID, Types.STRING);
        raw.add(h2);
        if (rocks) h2.setStateBackend(new org.apache.flink.contrib.streaming.state.EmbeddedRocksDBStateBackend());
        h2.initializeState(cp);
        h2.open();
        h2.setStateTtlProcessingTime(pt);
        h2.setProcessingTime(pt);
        for (int i = 0; i < 5; i++) {
            long c = t + (i + 1) * 10 * S;
            h2.setStateTtlProcessingTime(c + LAG);
            h2.setProcessingTime(c + LAG);
            h2.processElement(crash(c, 1, 0).json(), c + LAG);
        }
        assertEquals("crash_stopped notifies after the restore", 1, e.store.notifiedCount(V, STOPPED));
    }

    /** A reload with identical rows (a new snapshot object) changes nothing: a held latch stays suppressed. */
    @Test
    public void sameConfigReload_heldLatchStaysSuppressed() throws Exception {
        EngineHarness e = start(crashRows());
        crashThenKeyOff(e);
        setRows(e, crashRows());
        long before = e.engine.onsetSuppressed();
        talk(e, T0 + LATER, 5, 1, 0); // latch still 1, car stopped again
        assertEquals("no re-send after a same-config reload", 1, count(e, STOPPED));
        assertEquals(before + 1, e.engine.onsetSuppressed());
    }

    /** The tracker's mark is valid only for its fingerprint. */
    @Test
    public void onsetTracker_markValid_fingerprint() {
        OnsetTracker t = new OnsetTracker();
        t.onReading(1, 100);
        assertTrue(t.markAlerted(1_000, "P0|43200000|a,b"));
        assertTrue(t.markValid("P0|43200000|a,b"));
        assertFalse("other configuration", t.markValid("P3|1000|c"));
        assertFalse("suppression off", t.markValid(null));
        t.restartOnset();
        assertEquals("held latch: new onset at the last reading", 100L, t.onsetCarMs);
        assertFalse(t.suppresses(2_000));
        assertTrue("the next alert can be marked", t.markAlerted(3_000, "P0|43200000|a,b"));
    }

    // ── security g6 c4 W1 + S1: gaps across restarts (nothing transient decides validity) ──

    /** Restores a checkpoint of {@code e} into a new engine on the same rule source and store. */
    private KeyedOneInputStreamOperatorTestHarness<String, String, String> checkpointAndRestart(EngineHarness e,
            long pt) throws Exception {
        OperatorSubtaskState cp = e.h.snapshot(1L, pt);
        e.h.close();
        e.h = null;
        CriticalEventEngine engine2 = new CriticalEventEngine(FixedRuleSource.ref(e.id),
                InMemoryEpisodeStore.factory(e.id), v -> null);
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h2 = new KeyedOneInputStreamOperatorTestHarness<>(
                new KeyedProcessOperator<>(engine2), CriticalEventEngine.VEHICLE_ID, Types.STRING);
        raw.add(h2);
        if (rocks) h2.setStateBackend(new org.apache.flink.contrib.streaming.state.EmbeddedRocksDBStateBackend());
        h2.initializeState(cp);
        h2.open();
        h2.setStateTtlProcessingTime(pt);
        h2.setProcessingTime(pt);
        return h2;
    }

    /** Crash B on the restored harness: latch 1, stopped, 5 readings from {@code T0 + LATER}, then 40 s on. */
    private static void crashBAfterRestore(KeyedOneInputStreamOperatorTestHarness<String, String, String> h)
            throws Exception {
        long c = T0 + LATER;
        for (int i = 0; i < 5; i++) {
            c = T0 + LATER + i * 10 * S;
            h.setStateTtlProcessingTime(c + LAG);
            h.setProcessingTime(c + LAG);
            h.processElement(crash(c, 1, 0).json(), c + LAG);
        }
        h.setStateTtlProcessingTime(c + LAG + 40 * S);
        h.setProcessingTime(c + LAG + 40 * S);
    }

    private static List<ObjectNode> crashRowsDisabled() throws Exception {
        List<ObjectNode> off = new ArrayList<>();
        for (ObjectNode r : crashRows()) { ObjectNode d = r.deepCopy(); d.put("enabled", false); off.add(d); }
        return off;
    }

    /**
     * Probe C4-3: crash A notifies; the crash rows are disabled while the latch resets; they are re-enabled and the job
     * sees that through another car; hours later (car V silent) the job restarts from a checkpoint; crash B. The
     * disabled rows fed the tracker, so the reset is in keyed state and B notifies.
     */
    @Test
    public void latchResetWhileRowsDisabled_reEnableSeen_laterRestart_crashBNotifies() throws Exception {
        EngineHarness e = start(crashRows());
        long last = talk(e, T0, 3, 1, 0); // crash A
        assertEquals(1, e.store.notifiedCount(V, STOPPED));
        setRows(e, crashRowsDisabled());
        last = talk(e, T0 + 5 * 60 * S, 10, 0, 0); // latch reset while the rows are off
        setRows(e, crashRows());
        long o = last + 60 * S;
        e.feed(Records.sim("V-OTHER", o).put("crash_detected", 0).put("speed", 30), o + LAG);
        long pt = T0 + 2 * H;
        e.advanceTo(pt);
        crashBAfterRestore(checkpointAndRestart(e, pt));
        assertEquals("crash B's crash_stopped notifies", 2, e.store.notifiedCount(V, STOPPED));
    }

    /**
     * Probe C4-1: as C4-3, but the job restarts before it loads the re-enable (the rows are re-enabled in the table
     * while it is down). Crash B notifies.
     */
    @Test
    public void latchResetWhileRowsDisabled_restartBeforeReEnable_crashBNotifies() throws Exception {
        EngineHarness e = start(crashRows());
        long last = talk(e, T0, 3, 1, 0); // crash A
        assertEquals(1, e.store.notifiedCount(V, STOPPED));
        setRows(e, crashRowsDisabled());
        last = talk(e, T0 + 5 * 60 * S, 10, 0, 0); // latch reset while the rows are off
        long pt = last + LAG + S;
        e.advanceTo(pt);
        setRows(e, crashRows()); // re-enabled before the restarted job's first load
        crashBAfterRestore(checkpointAndRestart(e, pt));
        assertEquals("crash B's crash_stopped notifies", 2, e.store.notifiedCount(V, STOPPED));
    }

    /**
     * Row-deleted gap: crash A notifies; the crash rows are deleted while the car reports the latch reset (its records
     * are stubs then, as no row reads 1407 or speed); the rows are added back; the job restarts from a checkpoint;
     * crash B. The car's tracker of the undeclared key was deleted on its next record, so B notifies.
     */
    @Test
    public void latchResetWhileRowsDeleted_reAdded_restart_crashBNotifies() throws Exception {
        EngineHarness e = start(crashRows());
        long last = talk(e, T0, 3, 1, 0); // crash A
        assertEquals(1, e.store.notifiedCount(V, STOPPED));
        setRows(e, new ArrayList<>());
        last = talk(e, T0 + 5 * 60 * S, 10, 0, 0); // latch reset, no row declares the key
        setRows(e, crashRows());
        long pt = last + LAG + H;
        e.advanceTo(pt);
        crashBAfterRestore(checkpointAndRestart(e, pt));
        assertEquals("crash B's crash_stopped notifies", 2, e.store.notifiedCount(V, STOPPED));
    }

    /**
     * S1: crash A notifies and expires with the latch held (no episode open, so the reset below closes nothing and
     * no CLEARED resets the tracker); a P3 sibling makes the key inconsistent while the latch resets; the key is
     * consistent again (same fingerprint as A's mark) and the job restarts from a checkpoint; crash B. The
     * inconsistent rows fed the tracker (c3 W1 (a)), so B notifies.
     */
    @Test
    public void latchResetDuringInconsistentWindow_consistentAgain_restart_crashBNotifies() throws Exception {
        EngineHarness e = start(crashRows());
        talk(e, T0, 3, 1, 0); // crash A
        assertEquals(1, e.store.notifiedCount(V, STOPPED));
        e.advanceTo(EXPIRED_AT);
        assertEquals(Episode.Status.EXPIRED, e.store.episodes(V, STOPPED).get(0).status);
        List<ObjectNode> mixed = new ArrayList<>(crashRows());
        mixed.add(infoRow("signal(1407) == 1 AND signal(66) > 200"));
        setRows(e, mixed); // inconsistent
        long last = talk(e, EXPIRED_AT + 60 * S, 10, 0, 0); // latch reset
        setRows(e, crashRows()); // consistent again
        long pt = last + LAG + 60 * S;
        e.advanceTo(pt);
        crashBAfterRestore(checkpointAndRestart(e, pt));
        assertEquals("crash B's crash_stopped notifies", 2, e.store.notifiedCount(V, STOPPED));
    }

    // ── fix B14 (security g6 c5 W1): latch bounds can't hide the reset ─────────

    private static void setRules(EngineHarness e, List<EventRule> rules) {
        FixedRuleSource.set(e.id, catalog(), rules);
    }

    /** The crash rows with 1407 {@code valid_min: 1} (the reviewer's narrowing) and {@code enabled} set, as JSON. */
    private static List<ObjectNode> narrowedRows(boolean enabled) throws Exception {
        List<ObjectNode> out = new ArrayList<>();
        for (ObjectNode r : crashRows()) {
            r.put("enabled", enabled);
            for (JsonNode i : r.path("inputs"))
                if (i.path("signal_id").asInt() == 1407) ((ObjectNode) i).put("valid_min", 1.0);
            out.add(r);
        }
        return out;
    }

    /** The rules a snapshot keeps from {@code rows}: refused rows leave it, as in {@code EventRuleSource}. */
    private static List<EventRule> validatedOnly(List<ObjectNode> rows) {
        List<EventRule> out = new ArrayList<>();
        for (ObjectNode r : rows) {
            EventRuleValidator.Result res = EventRuleValidator.validate(r, catalog());
            if (res.isOk()) out.add(res.rule);
        }
        return out;
    }

    /**
     * Probe C5-1: crash A notifies; the crash rows are disabled with 1407 {@code valid_min: 1} (built past the
     * validator) while the car reports 10 × 0; they are re-enabled as before; crash B 13 h later. The trackers take
     * every 0 whatever the rows' bounds, so they saw the reset: B notifies and nothing is suppressed.
     */
    @Test
    public void c51_latchResetWhileRowsDisabledAndNarrowed_crashBNotifies() throws Exception {
        EngineHarness e = start(crashRows());
        talk(e, T0, 3, 1, 0); // crash A
        assertEquals(1, e.store.notifiedCount(V, STOPPED));
        setRules(e, crashRulesBounded(1, 1, false));
        talk(e, T0 + 5 * 60 * S, 10, 0, 0); // latch reset, outside the disabled rows' bounds
        setRows(e, crashRows());
        e.advanceTo(EXPIRED_AT);
        long last = talk(e, T0 + LATER, 5, 1, 0); // crash B
        e.advanceTo(last + LAG + 40 * S);
        assertEquals("crash B's crash_stopped notifies", 2, e.store.notifiedCount(V, STOPPED));
        assertEquals("nothing suppressed", 0, e.engine.onsetSuppressed());
    }

    /** C5-1 through the validator: the narrowed rows are refused, leave the snapshot, and the tracker is deleted. */
    @Test
    public void c51_viaValidator_narrowedRowsRefused_crashBNotifies() throws Exception {
        EngineHarness e = start(crashRows());
        talk(e, T0, 3, 1, 0); // crash A
        List<EventRule> snap = validatedOnly(narrowedRows(false));
        assertTrue("both narrowed rows refused", snap.isEmpty());
        setRules(e, snap);
        talk(e, T0 + 5 * 60 * S, 10, 0, 0);
        setRows(e, crashRows());
        e.advanceTo(EXPIRED_AT);
        long last = talk(e, T0 + LATER, 5, 1, 0); // crash B
        e.advanceTo(last + LAG + 40 * S);
        assertEquals("crash B's crash_stopped notifies", 2, e.store.notifiedCount(V, STOPPED));
        assertEquals("nothing suppressed", 0, e.engine.onsetSuppressed());
    }

    /**
     * Probe C5-3: the enabled crash rows bound 1407 to [1, 1] permanently (built past the validator). Crash A
     * notifies and expires, the car reports 10 × 0, crash B 13 h after A. The 0s reach the tracker, so each crash
     * notifies and nothing is suppressed.
     */
    @Test
    public void c53_rowsNarrowedPermanently_eachCrashNotifies() throws Exception {
        EngineHarness e = startRules(crashRulesBounded(1, 1, true));
        talk(e, T0, 3, 1, 0); // crash A
        assertEquals(1, e.store.notifiedCount(V, STOPPED));
        e.advanceTo(EXPIRED_AT);
        talk(e, EXPIRED_AT + 60 * S, 10, 0, 0); // latch reset
        long last = talk(e, T0 + LATER, 5, 1, 0); // crash B
        e.advanceTo(last + LAG + 40 * S);
        assertEquals("crash B's crash_stopped notifies", 2, e.store.notifiedCount(V, STOPPED));
        assertEquals("nothing suppressed", 0, e.engine.onsetSuppressed());
    }

    /**
     * C5-3 through the validator: permanently narrowed rows are refused, so the snapshot holds no crash row and no
     * onset key. Crash A then crash B with the rows widened again: no tracker existed to suppress B's P0.
     */
    @Test
    public void c53_viaValidator_narrowedRowsRefused_laterP0NotSuppressed() throws Exception {
        List<EventRule> snap = validatedOnly(narrowedRows(true));
        assertTrue("both narrowed rows refused", snap.isEmpty());
        EngineHarness e = startRules(snap);
        talk(e, T0, 3, 1, 0); // crash A: no row
        assertEquals(0, e.store.notifiedCount(V, STOPPED));
        setRows(e, crashRows()); // the operator fixes the bounds
        e.advanceTo(EXPIRED_AT);
        long last = talk(e, T0 + LATER, 5, 1, 0); // crash B, latch still 1 (held since A)
        e.advanceTo(last + LAG + 40 * S);
        assertEquals("crash B's crash_stopped notifies", 1, e.store.notifiedCount(V, STOPPED));
        assertEquals("nothing suppressed", 0, e.engine.onsetSuppressed());
    }
}
