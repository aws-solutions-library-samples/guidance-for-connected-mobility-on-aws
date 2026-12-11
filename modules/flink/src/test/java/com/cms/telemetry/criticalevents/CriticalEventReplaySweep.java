// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.Assume;
import org.junit.Test;

import java.io.File;
import java.io.PrintWriter;
import java.nio.charset.StandardCharsets;
import java.util.*;
import java.util.function.BiConsumer;

/**
 * T5.1 tuning sweep and the alerts-per-leak table (spec Q6). Not a gate: it runs only with {@code -Dce.sweep=1}
 * and writes {@code target/ce-replay-sweep.md}. The gate is {@link CriticalEventReplayTest} at the tuned values.
 *
 * <p>Each threshold is swept alone from the tuned values ({@link ReplayRules#defaults()}). Per candidate it reports,
 * per event, the scenario runs that notify exactly once (and, for the fast leak, before the 15 PSI line) out of all
 * scenario runs, the false notifications on runs that must stay silent, and the fast leak's smallest lead over the
 * 15 PSI line. Cadences: as recorded (simulator 15 s), FWE every other record (30 s), and FWE every other record with
 * 29 ms drift per reading (30.029 s, the median seen on staging FWE cars uploading every 30 s).
 */
public class CriticalEventReplaySweep {

    private static final SignalCatalog CAT = TestCatalog.vssCatalog();

    /** One replay of a named run; {@code kind} says what it must do. */
    private static final class Case {
        final String name; final String kind; final ReplayRunner.Cadence cadence; final List<JsonNode> recs;
        Case(String name, String kind, ReplayRunner.Cadence cadence, List<JsonNode> recs) {
            this.name = name; this.kind = kind; this.cadence = cadence; this.recs = recs;
        }
    }

    private static List<Case> cases() throws Exception {
        List<Case> out = new ArrayList<>();
        for (String p : ReplayFixtures.profiles()) {
            String kind = p.startsWith("tire_fast_leak") ? "FL"
                    : p.startsWith("engine_overheat") ? "EO"
                    : p.startsWith("tire_overheat") ? "TO"
                    : p.startsWith("normal_") || p.startsWith("tire_gradual_leak") ? "QUIET"
                    : "INFO"; // tire_slow_leak, tire_blowout (T1.4): reported, not judged
            List<JsonNode> recs = ReplayFixtures.records(p);
            out.add(new Case(p, kind, ReplayRunner.Cadence.AS_RECORDED, recs));
            if (p.contains("_fwe")) {
                out.add(new Case(p + "@30s", kind, ReplayRunner.Cadence.EVERY_OTHER, recs));
                out.add(new Case(p + "@30.029s", kind, ReplayRunner.Cadence.AS_RECORDED, everyOtherWithDrift(recs, 29)));
            }
        }
        for (String p : ReplayFixtures.stagingProfiles()) {
            out.add(new Case(p, "STAGING", ReplayRunner.Cadence.AS_RECORDED, ReplayFixtures.stagingRecords(p)));
        }
        return out;
    }

    /** Every other record, each kept record's car and arrival times moved by {@code driftMs × its index}. */
    static List<JsonNode> everyOtherWithDrift(List<JsonNode> recs, long driftMs) {
        List<JsonNode> out = new ArrayList<>();
        int kept = 0;
        for (int i = 0; i < recs.size(); i += 2) {
            ObjectNode r = recs.get(i).deepCopy();
            long d = driftMs * kept++;
            if (r.has("timestamp")) r.put("timestamp", r.get("timestamp").asLong() + d);
            if (r.has("vehicleTime")) r.put("vehicleTime", r.get("vehicleTime").asLong() + d);
            JsonNode st = r.get("signalTimes");
            if (st instanceof ObjectNode) {
                ObjectNode so = (ObjectNode) st;
                List<String> keys = new ArrayList<>();
                so.fieldNames().forEachRemaining(keys::add);
                for (String k : keys) so.put(k, so.get(k).asLong() + d);
            }
            out.add(r);
        }
        return out;
    }

    private static int n(ReplayRunner.Run r, String code) {
        ReplayRunner.AlertResult a = r.alerts.get(code);
        return a == null ? 0 : a.notifiedCount;
    }

    /** Per event: [hits, scenarioRuns, falseNotifications]; plus the fast leak's minimum lead (s). */
    private static String score(ReplayRules.Params p, List<Case> cases) throws Exception {
        List<EventRule> rules = EngineHarness.rules(ReplayRules.rows(p), CAT);
        int[] fl = new int[3], eo = new int[3], to = new int[3];
        double minLead = Double.MAX_VALUE;
        List<String> missed = new ArrayList<>();
        for (Case c : cases) {
            ReplayRunner.Run r = ReplayRunner.runRecords(c.name, c.cadence, CAT, rules, c.recs);
            int nfl = n(r, "EVT_TIRE_FAST_LEAK"), neo = n(r, "EVT_ENGINE_OVERHEAT_FAST"), nto = n(r, "EVT_TIRE_OVERHEAT");
            switch (c.kind) {
                case "FL": {
                    fl[1]++;
                    ReplayRunner.AlertResult a = r.alerts.get("EVT_TIRE_FAST_LEAK");
                    boolean before = a != null && a.firstNotifyCarMs != null
                            && (r.firstBelow15PsiCarMs == null || a.firstNotifyCarMs < r.firstBelow15PsiCarMs);
                    if (nfl == 1 && before) fl[0]++; else missed.add("FL:" + c.name + "=" + nfl);
                    if (a != null && a.firstNotifyCarMs != null && r.firstBelow15PsiCarMs != null)
                        minLead = Math.min(minLead, (r.firstBelow15PsiCarMs - a.firstNotifyCarMs) / 1000.0);
                    eo[2] += neo;
                    break;
                }
                case "EO":
                    eo[1]++;
                    if (neo == 1) eo[0]++; else missed.add("EO:" + c.name + "=" + neo);
                    fl[2] += nfl; to[2] += nto;
                    break;
                case "TO": {
                    to[1]++;
                    String want = c.name.contains("_no_wt") ? "car_wide" : "per_wheel";
                    ReplayRunner.AlertResult a = r.alerts.get("EVT_TIRE_OVERHEAT");
                    if (nto == 1 && a != null && want.equals(a.firstForm)) to[0]++;
                    else missed.add("TO:" + c.name + "=" + nto + (a == null ? "" : "/" + a.firstForm));
                    eo[2] += neo;
                    break;
                }
                case "QUIET":
                    fl[2] += nfl; eo[2] += neo; to[2] += nto;
                    if (nfl + neo + nto > 0) missed.add("QUIET:" + c.name + "=" + nfl + "/" + neo + "/" + nto);
                    break;
                case "STAGING":
                    fl[2] += nfl; eo[2] += neo; // tire overheating on staging: pre-T2.4 noise, not judged
                    if (nfl + neo > 0) missed.add("STAGING:" + c.name + "=" + nfl + "/" + neo);
                    break;
                default:
                    break;
            }
        }
        String lead = minLead == Double.MAX_VALUE ? "-" : String.format(Locale.ROOT, "%.0f", minLead);
        String miss = missed.isEmpty() ? "" : String.join(" ", missed.subList(0, Math.min(6, missed.size())))
                + (missed.size() > 6 ? " +" + (missed.size() - 6) : "");
        return String.format(Locale.ROOT, "FL %d/%d fp%d lead%ss | EO %d/%d fp%d | TO %d/%d fp%d | %s",
                fl[0], fl[1], fl[2], lead, eo[0], eo[1], eo[2], to[0], to[1], to[2], miss);
    }

    private static void sweep(PrintWriter w, List<Case> cases, String name, double[] values,
                              BiConsumer<ReplayRules.Params.Builder, Double> set) throws Exception {
        w.println("\n## " + name + "\n");
        for (double v : values) {
            ReplayRules.Params.Builder b = tuned();
            set.accept(b, v);
            w.println("- " + v + ": " + score(b.build(), cases));
            w.flush();
        }
    }

    /** A builder holding the tuned values (the defaults). */
    private static ReplayRules.Params.Builder tuned() {
        return new ReplayRules.Params.Builder();
    }

    @Test
    public void sweep() throws Exception {
        Assume.assumeTrue("run with -Dce.sweep=1", "1".equals(System.getProperty("ce.sweep")));
        List<Case> cases = cases();
        new File("target").mkdirs();
        try (PrintWriter w = new PrintWriter(new File("target/ce-replay-sweep.md"), StandardCharsets.UTF_8)) {
            w.println("# Replay sweep (" + cases.size() + " runs per candidate)\n");
            w.println("tuned: " + score(tuned().build(), cases));
            sweep(w, cases, "fast leak drop (kPa per 60 s window)", new double[]{6, 8, 10, 12, 14, 16, 18, 20, 22, 24, 26},
                    (b, v) -> b.fastLeakDropKpa = v);
            sweep(w, cases, "coolant rise (Celsius per window)", new double[]{1, 2, 3, 4, 5, 5.5, 6, 7, 8, 9},
                    (b, v) -> b.coolantRiseC = v);
            sweep(w, cases, "coolant floor (Celsius)", new double[]{95, 100, 105, 110, 115, 120, 125, 130},
                    (b, v) -> b.coolantFloorC = v);
            sweep(w, cases, "tire temp rise per wheel (Celsius per window)", new double[]{2, 3, 4, 5, 5.5, 6, 7, 8},
                    (b, v) -> b.tireTempRiseC = v);
            sweep(w, cases, "tire temp floor per wheel (Celsius)", new double[]{45, 50, 55, 60, 65, 71, 75, 80},
                    (b, v) -> b.tireTempFloorC = v);
            sweep(w, cases, "tire overheat pressure drop (kPa per window)", new double[]{2, 3, 4, 5, 6, 7, 8, 9, 10, 12},
                    (b, v) -> b.tirePressDropKpa = v);
            sweep(w, cases, "car-wide 211 rise (degF per window)", new double[]{4, 6, 8, 10, 12, 14},
                    (b, v) -> b.tireTempMaxRiseF = v);
            sweep(w, cases, "car-wide 211 floor (degF)", new double[]{120, 130, 140, 150, 160, 170},
                    (b, v) -> b.tireTempMaxFloorF = v);
            sweep(w, cases, "max_interval_ms (every input)", new double[]{30000, 31000, 32000, 40000, 45000},
                    (b, v) -> b.maxIntervalMs = (long) (double) v);
        }
    }

    /** Alerts per leak at the tuned values (spec Q6): per fast-leak and tire-overheating run. */
    @Test
    public void alertsPerLeak() throws Exception {
        Assume.assumeTrue("run with -Dce.sweep=1", "1".equals(System.getProperty("ce.sweep")));
        List<EventRule> rules = EngineHarness.rules(ReplayRules.rows(ReplayRules.defaults()), CAT);
        new File("target").mkdirs();
        try (PrintWriter w = new PrintWriter(new File("target/ce-alerts-per-leak.md"), StandardCharsets.UTF_8)) {
            w.println("| Run | P2 < 25 PSI | EVT_TIRE_FAST_LEAK | EVT_TIRE_OVERHEAT | C2206 < 15 PSI | Alerts | "
                    + "Fast leak lead over C2206 (s) | Fast leak after P2 (s) |");
            w.println("|---|---|---|---|---|---|---|---|");
            for (Case c : cases()) {
                if (!c.kind.equals("FL") && !c.kind.equals("TO") && !c.kind.equals("INFO")) continue;
                ReplayRunner.Run r = ReplayRunner.runRecords(c.name, c.cadence, CAT, rules, c.recs);
                int p2 = r.firstBelow25PsiCarMs != null ? 1 : 0, c2206 = r.firstBelow15PsiCarMs != null ? 1 : 0;
                int fl = n(r, "EVT_TIRE_FAST_LEAK"), to = n(r, "EVT_TIRE_OVERHEAT");
                ReplayRunner.AlertResult a = r.alerts.get("EVT_TIRE_FAST_LEAK");
                String lead = a != null && a.firstNotifyCarMs != null && r.firstBelow15PsiCarMs != null
                        ? String.valueOf((r.firstBelow15PsiCarMs - a.firstNotifyCarMs) / 1000) : "-";
                String afterP2 = a != null && a.firstNotifyCarMs != null && r.firstBelow25PsiCarMs != null
                        ? String.valueOf((a.firstNotifyCarMs - r.firstBelow25PsiCarMs) / 1000) : "-";
                w.println("| " + c.name + " | " + p2 + " | " + fl + " | " + to + " | " + c2206 + " | "
                        + (p2 + fl + to + c2206) + " | " + lead + " | " + afterP2 + " |");
            }
        }
    }
}
