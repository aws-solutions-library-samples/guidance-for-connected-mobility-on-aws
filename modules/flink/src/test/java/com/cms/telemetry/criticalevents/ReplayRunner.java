// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;

import java.util.*;

/**
 * T5.1 replay harness: feeds one fixture profile through {@link VssUnits} and the engine,
 * and returns a {@link Run} summarising what happened.
 */
public final class ReplayRunner {
    private ReplayRunner() {}

    /** Record cadence options. */
    public enum Cadence {
        /** All records as stored. */
        AS_RECORDED,
        /**
         * Keep every other record (1, 3, 5, …). Used for FWE profiles whose 30 s upload
         * interval would otherwise produce ~15 s effective windows; EVERY_OTHER gives 30 s.
         */
        EVERY_OTHER
    }

    /** Per-alert-code entry in a Run. */
    public static final class AlertResult {
        /** Number of episodes that were ever notified. */
        public int notifiedCount;
        /** Arrival (processing) time of the first notification — not car time despite the field name, or null. */
        public Long firstNotifyCarMs;
        /** Form of the first notified episode, or null. */
        public String firstForm;
        /** Matched label of the first notified episode, or null. */
        public String firstMatchedLabel;
    }

    /** Summary of one replay run. */
    public static final class Run {
        public final String profile;
        public final Cadence cadence;
        /** alert code → result */
        public final Map<String, AlertResult> alerts = new LinkedHashMap<>();
        /**
         * Arrival (processing) time — not car time despite the field name — of the first record whose
         * CMS-unit tire pressure is below 15 PSI on any wheel
         * (the staging C2206 row {@code maintenance.flat_tire}) — when that rule would fire; null if never.
         */
        public Long firstBelow15PsiCarMs;
        /** The same for below 25 PSI (the staging P2 row {@code maintenance.tire_pressure}); null if never. */
        public Long firstBelow25PsiCarMs;
        public long rateLimited;
        public long staleMatches;

        Run(String profile, Cadence cadence) {
            this.profile = profile;
            this.cadence = cadence;
        }

        public AlertResult alert(String code) {
            return alerts.computeIfAbsent(code, k -> new AlertResult());
        }
    }

    /**
     * Replays a simulator/MQTT/FWE profile from {@link ReplayFixtures#records}.
     * Car time is derived from vehicleTime (if present) or timestamp.
     */
    public static Run runProfile(String profile, Cadence cadence,
                                  SignalCatalog catalog, List<EventRule> rules) throws Exception {
        return doRun(profile, cadence, catalog, rules, ReplayFixtures.records(profile));
    }

    /**
     * Replays a staging profile from {@link ReplayFixtures#stagingRecords}.
     */
    public static Run runStaging(String profile, Cadence cadence,
                                  SignalCatalog catalog, List<EventRule> rules) throws Exception {
        return doRun(profile, cadence, catalog, rules, ReplayFixtures.stagingRecords(profile));
    }

    /** Replays the given records (already loaded or transformed) under the given name. */
    public static Run runRecords(String name, Cadence cadence, SignalCatalog catalog, List<EventRule> rules,
                                 List<JsonNode> recs) throws Exception {
        return doRun(name, cadence, catalog, rules, recs);
    }

    private static Run doRun(String profile, Cadence cadence,
                               SignalCatalog catalog, List<EventRule> rules,
                               List<JsonNode> recs) throws Exception {
        Run run = new Run(profile, cadence);
        VssUnits vss = VssUnits.forCatalog(catalog);

        String id = "replay-" + profile + "-" + cadence.name().toLowerCase() + "-" + System.nanoTime();
        try (EngineHarness h = EngineHarness.start(id, rules, catalog)) {
            int idx = 0;
            long pt = Long.MIN_VALUE;
            for (JsonNode rec : recs) {
                idx++;
                if (cadence == Cadence.EVERY_OTHER && (idx % 2 == 0)) continue;

                // Processing time = arrival: the record's timestamp (cloud receive time on FWE records, the car's
                // own time on simulator/MQTT records), never decreasing, as on the topic.
                pt = Math.max(pt, receiveTimeMs(rec));

                // PSI scan on the raw (CMS-unit) record (before VSS conversion)
                checkPsi(rec, run, pt);

                // Convert to VSS units and feed to engine
                JsonNode converted = vss.convert(rec);

                h.h.setStateTtlProcessingTime(pt);
                h.h.setProcessingTime(pt);
                h.h.processElement(converted.toString(), pt);
            }

            run.rateLimited = h.engine.rateLimited();
            run.staleMatches = h.engine.staleMatches();

            if (!recs.isEmpty()) {
                String vehicleId = recs.get(0).get("vehicleId").asText();
                String[] eventIds = {
                    TestCatalog.EVT_FAST_LEAK,
                    TestCatalog.EVT_OVERHEAT,
                    TestCatalog.EVT_TIRE_OVERHEAT
                };
                for (String eventId : eventIds) {
                    for (InMemoryEpisodeStore.Stored s : h.store.episodes(vehicleId, eventId)) {
                        if (!s.notified) continue;
                        String code = s.opened.alertCode;
                        AlertResult ar = run.alert(code);
                        ar.notifiedCount++;
                        long nat = s.notifiedAtMs != null ? s.notifiedAtMs : s.opened.openedAtCarMs;
                        if (ar.firstNotifyCarMs == null || nat < ar.firstNotifyCarMs) {
                            ar.firstNotifyCarMs = nat;
                            ar.firstForm = s.opened.form;
                            ar.firstMatchedLabel = s.opened.matchedLabel;
                        }
                    }
                }
            }
        }
        return run;
    }

    /** Car time from a record: vehicleTime if present and numeric, else timestamp. */
    private static long carTimeMs(JsonNode rec) {
        JsonNode vt = rec.get("vehicleTime");
        if (vt != null && !vt.isNull() && vt.isNumber()) return vt.asLong();
        JsonNode ts = rec.get("timestamp");
        if (ts != null && !ts.isNull() && ts.isNumber()) return ts.asLong();
        return 0L;
    }

    /** Arrival time: {@code timestamp} if numeric, else car time. */
    private static long receiveTimeMs(JsonNode rec) {
        JsonNode ts = rec.get("timestamp");
        if (ts != null && !ts.isNull() && ts.isNumber()) return ts.asLong();
        return carTimeMs(rec);
    }

    private static void checkPsi(JsonNode rec, Run run, long arrivalMs) {
        long carTime = arrivalMs;
        Iterator<Map.Entry<String, JsonNode>> it = rec.fields();
        while (it.hasNext()) {
            Map.Entry<String, JsonNode> e = it.next();
            if (!e.getValue().isNumber()) continue;
            if (!isPsiField(e.getKey())) continue;
            double v = e.getValue().asDouble();
            if (run.firstBelow15PsiCarMs == null && v < 15.0) run.firstBelow15PsiCarMs = carTime;
            if (run.firstBelow25PsiCarMs == null && v < 25.0) run.firstBelow25PsiCarMs = carTime;
        }
    }

    private static boolean isPsiField(String f) {
        // tire_pressure_*, tires??Pressure, tire_fl/fr/rl/rr
        if (f.startsWith("tire_pressure_")) return true;
        if (f.startsWith("tires") && f.endsWith("Pressure")) return true;
        if (f.equals("tire_fl") || f.equals("tire_fr") || f.equals("tire_rl") || f.equals("tire_rr")) return true;
        return false;
    }

    /** Renders a markdown table of runs (for target/critical-events-replay-results.md). */
    public static String markdown(List<Run> runs) {
        StringBuilder sb = new StringBuilder();
        sb.append("# Critical Events Replay Results\n\n");
        sb.append("| Profile | Cadence | FastLeak× | EngineOH× | TireOH× | Form | Label | Below15PSI | Below25PSI | RateLimit | StaleMatch |\n");
        sb.append("|---------|---------|-----------|-----------|---------|------|-------|------------|------------|-----------|------------|\n");
        for (Run r : runs) {
            int fl = r.alerts.containsKey("EVT_TIRE_FAST_LEAK") ? r.alerts.get("EVT_TIRE_FAST_LEAK").notifiedCount : 0;
            int oh = r.alerts.containsKey("EVT_ENGINE_OVERHEAT_FAST") ? r.alerts.get("EVT_ENGINE_OVERHEAT_FAST").notifiedCount : 0;
            int to = r.alerts.containsKey("EVT_TIRE_OVERHEAT") ? r.alerts.get("EVT_TIRE_OVERHEAT").notifiedCount : 0;
            AlertResult toRes = r.alerts.get("EVT_TIRE_OVERHEAT");
            String form = toRes != null && toRes.firstForm != null ? toRes.firstForm : "-";
            String label = toRes != null && toRes.firstMatchedLabel != null ? toRes.firstMatchedLabel : "-";
            sb.append("| ").append(r.profile).append(" | ").append(r.cadence)
              .append(" | ").append(fl).append(" | ").append(oh)
              .append(" | ").append(to).append(" | ").append(form)
              .append(" | ").append(label)
              .append(" | ").append(r.firstBelow15PsiCarMs != null ? r.firstBelow15PsiCarMs : "-")
              .append(" | ").append(r.firstBelow25PsiCarMs != null ? r.firstBelow25PsiCarMs : "-")
              .append(" | ").append(r.rateLimited)
              .append(" | ").append(r.staleMatches)
              .append(" |\n");
        }
        return sb.toString();
    }
}
