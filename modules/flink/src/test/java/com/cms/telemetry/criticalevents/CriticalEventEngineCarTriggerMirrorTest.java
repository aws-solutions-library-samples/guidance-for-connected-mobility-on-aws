// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;
import org.junit.After;
import org.junit.Test;

import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.function.Function;
import java.util.function.LongToDoubleFunction;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import static org.junit.Assert.*;

/**
 * T7.1b2: {@code deployment/scripts/tests/test_car_trigger_confirmable.py} ported onto the real engine. The car side
 * is the Python file's, line for line: frames at each input's DBC cycle with uniform arrival jitter, FWE v1.3.5's keep
 * rule, the car condition on windows anchored on the car's clock ({@code phase}), the trigger at the first TRUE
 * evaluation at or after the onset, both window-close models, and the last {@code maxSampleCount} samples per input
 * (the compiled figures, {@code test_upload_sizes_are_the_compiled_ones}). The cloud side is not mirrored: each upload
 * goes to {@link CriticalEventEngine} as a car-trigger record, one car per case, and "confirmed" is the episode the
 * re-check opens.
 *
 * <p>Same assertions as the Python file: every case of the four rows confirms at jitter 0, 5 and 20 ms over
 * {@link #SEEDS} jitter seeds per onset ({@code onset + k * 7919}; review t71 c1 W2: one seed passed the tire row by
 * luck); vibration lasting 20 s and a stall lasting 6.1 s always confirm, 15 s and 4 s may be missed (T7.1d: car
 * window W with {@code postTriggerCollectionDuration} W, floor 2W; the 2W car windows before it gave 40 s and 12.1 s);
 * a tire sensor fault triggers and never confirms. The upload is taken at trigger + P (the row's
 * {@code postTriggerCollectionDuration}, decision T1.1(d)). Jitter uses CPython's generator
 * ({@link PyRandom}, seeded as the Python file does), so every stream is the Python file's. Mutant "1401 back at
 * 100 ms" in {@link #OPTIONS} fails the tire test at jitter 5 and 20.
 *
 * <p>Heap backend only (review t71 c1 S3). The question here is whether the cloud rule confirms the car's upload,
 * which is the evaluator's arithmetic on scratch windows, not state persistence; {@link
 * CriticalEventEngineCarTriggerTest} runs the re-check on both the heap and the RocksDB backend, and this file's
 * thousands of cases (one car each) would take several times longer on RocksDB for no extra coverage.
 */
public class CriticalEventEngineCarTriggerMirrorTest {

    private static final String TIRE = "critical_event.tire_blowout";
    private static final String VIBRATION = "critical_event.wheel_vibration_severe";
    private static final String STALL = "critical_event.engine_stalled_moving";
    private static final String CRASH = "critical_event.crash_stopped";
    /** 60 s aligned; each case is {@link #CASE_SPAN_MS} later (a multiple of every window period). */
    private static final long BASE = 1_700_000_040_000L;
    private static final long CASE_SPAN_MS = 600_000L;
    private static final int[] JITTERS = {0, 5, 20};
    /** Jitter seeds per onset: {@code onset + k * SEED_STEP} for k in 0..SEEDS-1 (the Python file's). */
    private static final int SEEDS = 7;
    private static final long SEED_STEP = 7919L;

    /** DBC frame cycles ({@code compile_critical_campaigns.load_frame_cycles}). */
    private static final Map<Integer, Integer> FRAMES = Map.of(196, 1000, 199, 1000, 202, 1000, 205, 1000,
            1401, 100, 66, 100, 56, 100, 60, 100, 1407, 100);
    /** Compiled signalOptions: sid → {minimumSamplingIntervalMs, maxSampleCount} (half-cycle rule, t71 c1 W2). */
    private static final Map<String, Map<Integer, int[]>> OPTIONS = Map.of(
            TIRE, Map.of(196, new int[]{500, 10}, 199, new int[]{500, 10}, 202, new int[]{500, 10},
                    205, new int[]{500, 10}, 1401, new int[]{50, 91}),
            VIBRATION, Map.of(1401, new int[]{50, 401}, 66, new int[]{50, 401}),
            STALL, Map.of(56, new int[]{50, 121}, 66, new int[]{50, 121}, 60, new int[]{50, 121}),
            CRASH, Map.of(1407, new int[]{50, 1}, 66, new int[]{50, 1}));
    private static final Map<Integer, String> FIELDS = Map.of(196, "tire_pressure_fl", 199, "tire_pressure_fr",
            202, "tire_pressure_rl", 205, "tire_pressure_rr", 1401, "wheel_vibration", 66, "speed",
            56, "engine_rpm", 60, "ignition", 1407, "crash_detected");

    private static int seq = 0;
    private final List<EngineHarness> open = new ArrayList<>();
    private EngineHarness engine;
    private String event;
    private int car;

    @After
    public void closeAll() throws Exception {
        for (EngineHarness e : open) e.close();
    }

    // ── car side (the Python file's Window, Evaluator, _stream, _upload) ─────

    static final class Window {
        final long period, phase;
        boolean started;
        long start;
        List<Double> values = new ArrayList<>();
        List<Double> last, prev;

        Window(long period, long phase) {
            this.period = period;
            this.phase = phase;
        }

        long startOf(long t) {
            return Math.floorDiv(t - phase, period) * period + phase;
        }

        void add(long t, double v) {
            long w = startOf(t);
            if (!started) {
                started = true;
                start = w;
                values = new ArrayList<>(List.of(v));
                return;
            }
            if (t < start) return;
            if (w == start) {
                values.add(v);
                return;
            }
            List<Double> closed = values.size() >= 2 ? new ArrayList<>(values) : null;
            if (w == start + period) {
                prev = last;
                last = closed;
            } else {
                last = null;
                prev = closed;
            }
            start = w;
            values = new ArrayList<>(List.of(v));
        }
    }

    private static final Pattern FN = Pattern.compile(
            "(prev_)?last_window_(min|max|avg)\\(signal\\((\\d+)\\), (\\d+)\\)");
    private static final Pattern SIG = Pattern.compile("signal\\((\\d+)\\)");
    private static final Pattern CMP = Pattern.compile("^(.*?)\\s*(<=|>=|==|<|>)\\s*(-?[0-9.]+)$");

    /** The car condition: OR of ANDs of {@code <operand> <op> <number>} (the four rows' car forms). */
    static final class CarEvaluator {
        final String expr;
        final Map<String, Window> windows = new LinkedHashMap<>();
        final Map<Integer, Double> latest = new TreeMap<>();

        CarEvaluator(String expr, long phase) {
            this.expr = expr;
            Matcher m = FN.matcher(expr);
            while (m.find()) windows.putIfAbsent(m.group(3) + "/" + m.group(4),
                    new Window(Long.parseLong(m.group(4)), phase));
        }

        /** TRUE, FALSE or null (UNDEFINED: any undefined operand). */
        Boolean step(long t, int sid, double v) {
            latest.put(sid, v);
            for (Map.Entry<String, Window> w : windows.entrySet()) {
                if (Integer.parseInt(w.getKey().split("/")[0]) == sid) w.getValue().add(t, v);
            }
            boolean undefined = false;
            boolean any = false;
            for (String disj : expr.split(" OR ")) {
                boolean all = true;
                for (String conj : disj.split(" AND ")) {
                    Matcher c = CMP.matcher(conj.trim());
                    assertTrue(conj, c.matches());
                    Double x = operand(c.group(1).trim());
                    if (x == null) { undefined = true; continue; }
                    double k = Double.parseDouble(c.group(3));
                    boolean r;
                    switch (c.group(2)) {
                        case "<": r = x < k; break;
                        case ">": r = x > k; break;
                        case "<=": r = x <= k; break;
                        case ">=": r = x >= k; break;
                        default: r = x == k;
                    }
                    all &= r;
                }
                any |= all;
            }
            return undefined ? null : any;
        }

        private Double operand(String s) {
            Matcher f = FN.matcher(s);
            if (f.matches()) {
                Window w = windows.get(f.group(3) + "/" + f.group(4));
                List<Double> vals = f.group(1) != null ? w.prev : w.last;
                if (vals == null) return null;
                switch (f.group(2)) {
                    case "min": return vals.stream().mapToDouble(d -> d).min().getAsDouble();
                    case "max": return vals.stream().mapToDouble(d -> d).max().getAsDouble();
                    default: return vals.stream().mapToDouble(d -> d).average().getAsDouble();
                }
            }
            Matcher g = SIG.matcher(s);
            assertTrue(s, g.matches());
            return latest.get(Integer.parseInt(g.group(1)));
        }
    }

    /** One kept sample: (t, sid, v). */
    static final class R {
        final long t;
        final int sid;
        final double v;

        R(long t, int sid, double v) {
            this.t = t;
            this.sid = sid;
            this.v = v;
        }
    }

    private static final Comparator<R> ORDER = Comparator.<R>comparingLong(r -> r.t)
            .thenComparingInt(r -> r.sid).thenComparingDouble(r -> r.v);

    /**
     * Python's {@code random.Random(seed).randint} for a non-negative int seed below 2**32 (MT19937,
     * {@code init_by_array([seed])}, {@code _randbelow_with_getrandbits}), so the jittered streams are the Python
     * file's own. Pinned against CPython output by {@link #pythonRandom_matchesCPython}.
     */
    static final class PyRandom {
        private final int[] mt = new int[624];
        private int mti;

        PyRandom(long seed) {
            initGenrand(19650218);
            int[] key = {(int) seed};
            int i = 1, j = 0;
            for (int k = Math.max(624, key.length); k > 0; k--) {
                mt[i] = (mt[i] ^ ((mt[i - 1] ^ (mt[i - 1] >>> 30)) * 1664525)) + key[j] + j;
                i++; j++;
                if (i >= 624) { mt[0] = mt[623]; i = 1; }
                if (j >= key.length) j = 0;
            }
            for (int k = 623; k > 0; k--) {
                mt[i] = (mt[i] ^ ((mt[i - 1] ^ (mt[i - 1] >>> 30)) * 1566083941)) - i;
                i++;
                if (i >= 624) { mt[0] = mt[623]; i = 1; }
            }
            mt[0] = 0x80000000;
        }

        private void initGenrand(int s) {
            mt[0] = s;
            for (mti = 1; mti < 624; mti++) mt[mti] = 1812433253 * (mt[mti - 1] ^ (mt[mti - 1] >>> 30)) + mti;
        }

        private long next32() {
            if (mti >= 624) {
                for (int kk = 0; kk < 624; kk++) {
                    int y = (mt[kk] & 0x80000000) | (mt[(kk + 1) % 624] & 0x7fffffff);
                    mt[kk] = mt[(kk + 397) % 624] ^ (y >>> 1) ^ ((y & 1) != 0 ? 0x9908b0df : 0);
                }
                mti = 0;
            }
            int y = mt[mti++];
            y ^= (y >>> 11);
            y ^= (y << 7) & 0x9d2c5680;
            y ^= (y << 15) & 0xefc60000;
            y ^= (y >>> 18);
            return y & 0xffffffffL;
        }

        int randint(int a, int b) {
            long n = (long) b - a + 1;
            int k = 64 - Long.numberOfLeadingZeros(n);
            long r;
            do { r = next32() >>> (32 - k); } while (r >= n);
            return (int) (a + r);
        }
    }

    static List<R> stream(Map<Integer, LongToDoubleFunction> signals, Map<Integer, int[]> options, long length,
                          int jitter, long seed) {
        PyRandom rng = new PyRandom(seed);
        List<R> out = new ArrayList<>();
        int k = 0;
        for (Map.Entry<Integer, LongToDoubleFunction> s : new TreeMap<>(signals).entrySet()) {
            int sid = s.getKey();
            long iv = options.get(sid)[0];
            long cycle = FRAMES.get(sid);
            long nominal = 30 + 7L * k;
            Long last = null;
            while (nominal < length) {
                long t = nominal + (jitter > 0 ? rng.randint(-jitter, jitter) : 0);
                if (last == null || t >= last + iv) {
                    out.add(new R(t, sid, s.getValue().applyAsDouble(t)));
                    last = t;
                }
                nominal += cycle;
            }
            k++;
        }
        out.sort(ORDER);
        return out;
    }

    /** {upload time, samples}; upload time null when the car condition never fires. FWE uploads at trigger +
     * {@code post} the last {@code maxSampleCount} samples per input received up to then. */
    static Object[] upload(String condition, Map<Integer, int[]> options, List<R> readings, long onset, long phase,
                           boolean timerClose, long post) {
        CarEvaluator ev = new CarEvaluator(condition, phase);
        int trig = -1;
        for (int i = 0; i < readings.size(); i++) {
            R r = readings.get(i);
            if (Boolean.TRUE.equals(ev.step(r.t, r.sid, r.v)) && r.t >= onset) {
                trig = i;
                break;
            }
        }
        if (trig < 0) return new Object[]{null, List.of()};
        long t = readings.get(trig).t;
        List<R> before = new ArrayList<>(readings.subList(0, trig + 1));
        if (timerClose && !ev.windows.isEmpty()) {
            long boundary = Long.MAX_VALUE;
            for (Window w : ev.windows.values()) boundary = Math.min(boundary, w.startOf(t));
            final long b = boundary;
            before.removeIf(r -> r.t >= b);
            t = boundary;
        }
        if (post > 0) {
            t += post;
            final long end = t;
            before = new ArrayList<>();
            for (R r : readings) if (r.t <= end) before.add(r); // pre-trigger buffer plus the post-trigger samples
        }
        List<R> up = new ArrayList<>();
        for (Map.Entry<Integer, int[]> o : options.entrySet()) {
            List<R> mine = new ArrayList<>();
            for (R r : before) if (r.sid == o.getKey()) mine.add(r);
            up.addAll(mine.subList(Math.max(0, mine.size() - o.getValue()[1]), mine.size()));
        }
        up.sort(ORDER);
        return new Object[]{t, up};
    }

    // ── scripted events (the Python file's) ──────────────────────────────────

    private static LongToDoubleFunction step(long o, double before, double after) {
        return t -> t >= o ? after : before;
    }

    private static Map<Integer, LongToDoubleFunction> tire(long o) {
        return Map.of(196, step(o, 240.0, 0.0), 199, t -> 240.0, 202, t -> 240.0, 205, t -> 240.0,
                1401, step(o, 0.2, 2.0));
    }

    private static Map<Integer, LongToDoubleFunction> tireSensorFault(long o) {
        return Map.of(196, step(o, 240.0, 0.0), 199, t -> 240.0, 202, t -> 240.0, 205, t -> 240.0,
                1401, t -> 0.2);
    }

    private static Map<Integer, LongToDoubleFunction> vibration(long o) {
        return Map.of(1401, step(o, 0.2, 1.4), 66, t -> 60.0);
    }

    private static Map<Integer, LongToDoubleFunction> stalled(long o) {
        return Map.of(56, step(o, 2000.0, 0.0), 66, t -> 40.0, 60, t -> 1.0);
    }

    private static Function<Long, Map<Integer, LongToDoubleFunction>> vibrationFor(long durationMs) {
        return o -> Map.of(1401, t -> t >= o && t < o + durationMs ? 1.4 : 0.2, 66, t -> 60.0);
    }

    private static Function<Long, Map<Integer, LongToDoubleFunction>> stalledFor(long durationMs) {
        return o -> Map.of(56, t -> t >= o && t < o + durationMs ? 0.0 : 2000.0, 66, t -> 40.0, 60, t -> 1.0);
    }

    private static Map<Integer, LongToDoubleFunction> crash(long o) {
        return Map.of(1407, step(o, 0.0, 1.0),
                66, t -> t < o ? 60.0 : Math.max(0.0, 60.0 - 12.0 * (t - o) / 1000.0));
    }

    private static long[] range(long from, long to, long step) {
        List<Long> v = new ArrayList<>();
        for (long x = from; x < to; x += step) v.add(x);
        return v.stream().mapToLong(Long::longValue).toArray();
    }

    // ── cloud side: the real engine ──────────────────────────────────────────

    private void use(String eventId) throws Exception {
        List<EventRule> rules = EngineHarness.rules(CriticalEventEngineCarTriggerTest.fixtureRows(eventId),
                CriticalEventEngineCarTriggerTest.catalog());
        engine = EngineHarness.start("car-trigger-mirror-" + (seq++), rules, CriticalEventEngineCarTriggerTest.catalog());
        open.add(engine);
        event = eventId;
        car = 0;
    }

    private String carCondition() throws Exception {
        JsonNode row = CriticalEventEngineCarTriggerTest.fixtureRows(event).get(0);
        return row.get("car_form").get("condition").asText();
    }

    private long postTrigger() throws Exception {
        JsonNode row = CriticalEventEngineCarTriggerTest.fixtureRows(event).get(0);
        return row.get("car_form").path("postTriggerCollectionDuration").asLong(0);
    }

    /** True when the engine's re-check of this upload opens a notified, car-triggered episode. */
    private boolean confirms(long t, List<R> up) throws Exception {
        String vid = "MIRROR-" + (car++);
        long base = BASE + car * CASE_SPAN_MS;
        CriticalEventEngineCarTriggerTest.Upload u = new CriticalEventEngineCarTriggerTest.Upload();
        for (R r : up) u.add(FIELDS.get(r.sid), base + r.t, r.v);
        long now = base + t + 800;
        engine.feed(CriticalEventEngineCarTriggerTest.triggerRecord(vid,
                CriticalEventEngine.carCampaignName(event) + "@0123456789ab", now, u), now);
        List<InMemoryEpisodeStore.Stored> eps = engine.store.episodes(vid, event);
        if (eps.isEmpty()) return false;
        assertEquals(1, eps.size());
        assertEquals(CriticalEventEngine.TRIGGER_CAR, eps.get(0).opened.trigger);
        assertTrue("fresh and in order", eps.get(0).notified);
        return true;
    }

    /** {@link #failures(Function, long[], long, int, int)} on the onset's own seed only. */
    private List<String> failures(Function<Long, Map<Integer, LongToDoubleFunction>> signalsOf, long[] onsets,
                                  long length, int jitter) throws Exception {
        return failures(signalsOf, onsets, length, jitter, 1);
    }

    /** The Python file's {@code _failures}: (onset, k, phase, timerClose, t) of each case not confirmed. */
    private List<String> failures(Function<Long, Map<Integer, LongToDoubleFunction>> signalsOf, long[] onsets,
                                  long length, int jitter, int seeds) throws Exception {
        String cond = carCondition();
        long post = postTrigger();
        Map<Integer, int[]> options = OPTIONS.get(event);
        long maxWindow = 0;
        Matcher m = FN.matcher(cond);
        while (m.find()) maxWindow = Math.max(maxWindow, Long.parseLong(m.group(4)));
        long[] phases = maxWindow > 0 ? range(0, maxWindow, maxWindow / 8) : new long[]{0};
        List<String> bad = new ArrayList<>();
        for (long onset : onsets) {
            for (int k = 0; k < (jitter > 0 ? seeds : 1); k++) { // no jitter: every seed gives the same stream
                List<R> readings = stream(signalsOf.apply(onset), options, length, jitter, onset + k * SEED_STEP);
                for (long phase : phases) {
                    for (boolean timerClose : new boolean[]{false, true}) {
                        Object[] tu = upload(cond, options, readings, onset, phase, timerClose, post);
                        @SuppressWarnings("unchecked") List<R> up = (List<R>) tu[1];
                        if (tu[0] == null || !confirms((Long) tu[0], up)) {
                            bad.add("(" + onset + ", " + k + ", " + phase + ", " + timerClose + ", " + tu[0] + ")");
                        }
                    }
                }
            }
        }
        return bad;
    }

    // ── tests ─────────────────────────────────────────────────────────────────

    @Test
    public void tireBlowout_everyJitterAndPhase_confirms() throws Exception {
        for (int j : JITTERS) {
            use(TIRE);
            assertEquals("jitter " + j, List.of(), failures(o -> tire(o), range(20000, 23000, 375), 45000, j, SEEDS));
        }
    }

    @Test
    public void wheelVibration_everyJitterAndPhase_confirms() throws Exception {
        for (int j : JITTERS) {
            use(VIBRATION);
            assertEquals("jitter " + j, List.of(), failures(o -> vibration(o), range(30000, 40000, 2450), 110000, j, SEEDS));
        }
    }

    @Test
    public void engineStalled_everyJitterAndPhase_confirms() throws Exception {
        for (int j : JITTERS) {
            use(STALL);
            assertEquals("jitter " + j, List.of(), failures(o -> stalled(o), range(20000, 26000, 1450), 50000, j, SEEDS));
        }
    }

    @Test
    public void crashStopped_everyJitter_confirms() throws Exception {
        for (int j : JITTERS) {
            use(CRASH);
            assertEquals("jitter " + j, List.of(), failures(o -> crash(o), range(20000, 22000, 650), 40000, j, SEEDS));
        }
    }

    /** Detection floor, T7.1d (car window W, P = W): 20 s always alerts, 15 s may be missed. */
    @Test
    public void vibrationDetectionFloor() throws Exception {
        for (int j : new int[]{0, 5}) {
            use(VIBRATION);
            long[] onsets = range(30000, 40000, 2450);
            assertEquals("jitter " + j, List.of(), failures(vibrationFor(20000), onsets, 110000, j));
            assertNotEquals("jitter " + j, List.of(), failures(vibrationFor(15000), onsets, 110000, j));
        }
    }

    /** 6.1 s always alerts, 4 s may be missed. */
    @Test
    public void stallDetectionFloor() throws Exception {
        for (int j : new int[]{0, 5}) {
            use(STALL);
            long[] onsets = range(20000, 26000, 1450);
            assertEquals("jitter " + j, List.of(), failures(stalledFor(6100), onsets, 50000, j));
            assertNotEquals("jitter " + j, List.of(), failures(stalledFor(4000), onsets, 50000, j));
        }
    }

    /** A dead TPMS sensor (FL to 0 kPa, 1401 smooth): the car form triggers, the engine never confirms. */
    @Test
    public void tireSensorFault_triggers_neverConfirms() throws Exception {
        use(TIRE);
        String cond = carCondition();
        Map<Integer, int[]> options = OPTIONS.get(TIRE);
        int triggered = 0, confirmed = 0;
        for (long onset : range(20000, 23000, 375)) {
            List<R> readings = stream(tireSensorFault(onset), options, 45000, 0, onset);
            for (long phase : range(0, 3000, 375)) {
                for (boolean timerClose : new boolean[]{false, true}) {
                    Object[] tu = upload(cond, options, readings, onset, phase, timerClose, postTrigger());
                    if (tu[0] == null) continue;
                    triggered++;
                    @SuppressWarnings("unchecked") List<R> up = (List<R>) tu[1];
                    if (confirms((Long) tu[0], up)) confirmed++;
                }
            }
        }
        assertTrue("the car form must fire on the dead sensor", triggered > 0);
        assertEquals(0, confirmed);
        assertEquals(triggered, engine.engine.carTriggerNotConfirmed());
    }

    /** CPython 3.13 {@code random.Random(s)}: 12 {@code randint(-5, 5)} then 6 {@code randint(-20, 20)}. */
    @Test
    public void pythonRandom_matchesCPython() {
        Map<Long, int[]> want = Map.of(
                20000L, new int[]{1, 0, -1, 1, -3, 4, -2, -4, 4, 0, 2, 1, 3, -6, 20, -20, 10, 10},
                0L, new int[]{1, 1, -5, -1, 3, 2, 1, -1, 2, 0, 4, -2, 12, -12, -2, -12, -14, 19},
                21500L, new int[]{3, 3, -2, 3, 0, -3, -5, -1, 2, 0, -3, -4, 13, -11, 7, -12, -15, -5});
        for (Map.Entry<Long, int[]> w : want.entrySet()) {
            PyRandom r = new PyRandom(w.getKey());
            int[] got = new int[18];
            for (int i = 0; i < 18; i++) got[i] = i < 12 ? r.randint(-5, 5) : r.randint(-20, 20);
            assertArrayEquals("seed " + w.getKey(), w.getValue(), got);
        }
    }

    /** The port's car side matches the Python file's mirror semantics ({@code test_window_mirror_semantics}). */
    @Test
    public void windowMirrorSemantics() {
        Window w = new Window(1000, 0);
        w.add(100, 1.0);
        w.add(600, 3.0);
        w.add(1200, 5.0);
        assertEquals(List.of(1.0, 3.0), w.last);
        assertNull(w.prev);
        w.add(1500, 7.0);
        w.add(3100, 9.0);
        assertNull(w.last);
        assertEquals(List.of(5.0, 7.0), w.prev);
        CarEvaluator ev = new CarEvaluator("last_window_max(signal(1), 1000) < 5 AND signal(2) == 1", 0);
        assertNull(ev.step(100, 1, 1.0));
        assertNull(ev.step(600, 1, 2.0));
        assertNull(ev.step(1100, 1, 9.0));
        assertEquals(Boolean.TRUE, ev.step(1200, 2, 1.0));
    }
}
