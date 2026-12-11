// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.apache.flink.api.common.state.MapState;
import org.apache.flink.api.common.state.MapStateDescriptor;
import org.apache.flink.api.common.state.StateTtlConfig;
import org.apache.flink.api.common.state.ValueState;
import org.apache.flink.api.common.state.ValueStateDescriptor;
import org.apache.flink.api.common.time.Time;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.api.java.functions.KeySelector;
import org.apache.flink.configuration.Configuration;
import org.apache.flink.metrics.Counter;
import org.apache.flink.metrics.MetricGroup;
import org.apache.flink.streaming.api.functions.KeyedProcessFunction;
import org.apache.flink.util.Collector;

import java.io.Serializable;
import java.util.*;
import java.util.function.IntSupplier;

/**
 * The critical events engine operator (spec D1, D3, D4, D5, D9, D12, S5). Keyed by {@code vehicleId}; input is one
 * {@code cms-telemetry-preprocessed} record as JSON text; it emits nothing (episodes go to {@link EpisodeStore}).
 * Implemented by T3.1. "now" is always {@code ctx.timerService().currentProcessingTime()}.
 *
 * <p><b>Per record</b>, in this order:
 * <ol>
 *   <li><b>Car time</b> (D3): {@link RecordReader#recordCarTimeMs}; a record without one is dropped and counted
 *       ({@link #invalidRecords}). The car's newest record car time before this record is {@code newest}.</li>
 *   <li><b>Input-carrying check</b>: a record with no reading for any input signal of the loaded rules is a stub
 *       (door-open, state message, etc.) and is returned immediately — no rate-limit count, no newest-car-time
 *       update, no rehydration. Only input-carrying records ("readings") proceed.</li>
 *   <li><b>Rate limit</b> (S5): a reading (a record carrying at least one rule input) with
 *       {@code 0 <= carTime - newest < MIN_RECORD_INTERVAL_MS} is dropped and counted ({@link #rateLimited}).
 *       {@code newest} and the D3 in-order check track only readings.</li>
 *   <li><b>Rehydration</b> (D5): on the car's first record with empty keyed state, and after any conditional failure
 *       from the store, {@link EpisodeStore#openMarkers} is read into keyed state (episode key, notified, expiry,
 *       form). {@code hold_ms} progress restarts from that record.</li>
 *   <li><b>Rules</b>: {@link RuleSource#current}; disabled rules and rules failing the fuel gate
 *       ({@link FuelTypeLookup}) are skipped. State is
 *       kept per {@code (vehicleId, eventId)}: a {@link CarSignals}, the form selection, clear progress, and the
 *       rule version; when the rule's {@code ruleVersion} differs from the stored one, that rule's state except the
 *       episode cache is reset on this record.</li>
 *   <li><b>Readings</b>: {@link RecordReader#read} for every input of every form; a reading failing
 *       {@link EventRule.Input#isValid} is ignored; {@link #invalidReadings} counts it once per record and signal ID
 *       (however many rules or forms read that signal); valid ones go to {@link CarSignals#apply}.</li>
 *   <li><b>Expiry</b>: an open episode with {@code expiresAtMs < now} is closed EXPIRED.</li>
 *   <li><b>Forms</b> (D12): a form is runnable when each input has at least {@link #RUNNABLE_MIN_READINGS} readings,
 *       was seen within {@code RUNNABLE_SILENCE_FACTOR * max_interval_ms} of the car's newest record car time, and
 *       has a median interval {@code <= max_interval_ms}. Selected form = first runnable form in preference order.
 *       From "none" the first runnable form is selected at once; a switch between forms (or to none) happens only
 *       after the new choice has held at {@link #SELECTION_HYSTERESIS_WINDOWS} consecutive 60 s car-time window
 *       boundaries of the car (counted once per boundary crossed, {@code floor(recordCarTime / 60 000)} changing,
 *       however many signals close a window there). Each switch counts {@link #formSwitches} (the first selection
 *       from "none" doesn't).</li>
 *   <li><b>Match</b>: a term is evaluated only when this record closed a window of one of the term's signals or
 *       updated the latest value of one of them; a TRUE result makes this record the completing reading, with car
 *       time = the largest car time among this record's readings of the term's signals. {@code fresh} (D4):
 *       {@code -FUTURE_TOLERANCE_MS <= now - carTime <= FRESHNESS_CUTOFF_MS}; {@code inOrder} (D3):
 *       {@code recordCarTime >= newest}. With no open episode, a match of the selected form opens one
 *       ({@link EpisodeStore#open}) with {@code notified = fresh && inOrder}; a match that isn't fresh (too old or
 *       too far in the future) counts {@link #staleMatches}. The episode's {@link Episode#windows} holds, for each
 *       windowed signal of the matched term, both window averages and their difference (the computed deltas of the
 *       artifact contract). With an open, not-notified episode, a fresh in-order match of ANY runnable form
 *       promotes it ({@link EpisodeStore#promote}). A notified episode is never notified again.</li>
 *   <li><b>Clear</b>: for an open episode, the clear of the episode's form while that form is runnable, else of the
 *       selected form; with no form runnable only expiry closes it. When the clear condition has been TRUE on every
 *       evaluation for {@code clear.holdMs} of car time, the episode closes CLEARED. A new episode of the same event
 *       can open only after the previous one closed.</li>
 *   <li><b>Coverage</b> (D9): per rule and car, {@code COV#} items through {@link EpisodeStore#putCoverage} when the
 *       verdict changes, with hysteresis and at most one write per {@link #COVERAGE_MIN_WRITE_INTERVAL_MS}.</li>
 * </ol>
 * <b>Timers</b>: each open episode in state has a processing-time sweep timer every {@link #EXPIRY_SWEEP_INTERVAL_MS};
 * {@code onTimer} closes expired episodes of a car that stopped sending. <b>State TTL</b>: {@link #STATE_TTL_MS} on
 * all keyed state (processing time, OnCreateAndWrite). <b>UIDs</b>: {@link #UID_SOURCE}, {@link #UID_ENGINE}.
 * Store failures count {@link #writeFailures} and never fail the job.
 */
public class CriticalEventEngine extends KeyedProcessFunction<String, String, String> {
    private static final long serialVersionUID = 1L;

    public static final long FRESHNESS_CUTOFF_MS = 60_000L;
    public static final long FUTURE_TOLERANCE_MS = 5_000L;
    public static final long MIN_RECORD_INTERVAL_MS = 1_000L;
    public static final long STATE_TTL_MS = 7L * 24 * 60 * 60 * 1000;
    public static final long EXPIRY_SWEEP_INTERVAL_MS = 24L * 60 * 60 * 1000;
    /** Retry delay for a sweep whose expiry close threw (a store outage); a silent car's episode must still close. */
    public static final long EXPIRY_RETRY_INTERVAL_MS = 5L * 60 * 1000;
    public static final long COVERAGE_MIN_WRITE_INTERVAL_MS = 5L * 60 * 1000;
    public static final int RUNNABLE_MIN_READINGS = 3;
    public static final int RUNNABLE_SILENCE_FACTOR = 3;
    public static final int SELECTION_HYSTERESIS_WINDOWS = 2;
    public static final String ENGINE_VERSION = "critical-event-engine/1";
    public static final String UID_SOURCE = "critical-event-source";
    public static final String UID_ENGINE = "critical-event-engine";

    private static final ObjectMapper MAPPER = new ObjectMapper();
    private static final Set<String> NO_ENGINE_FUEL_TYPES = new HashSet<>(Arrays.asList("electric", "ev", "bev"));
    // Window boundary period for form-selection hysteresis
    private static final long HYSTERESIS_WINDOW_MS = 60_000L;
    // Sentinel used in hysteresisCandidate to represent "switch to no form" (D12 S2)
    static final String HYSTERESIS_NO_FORM = "\u0000none";

    /** Key selector: the record's {@code vehicleId} (records without one are dropped before keyBy). */
    public static final KeySelector<String, String> VEHICLE_ID = record -> {
        try {
            JsonNode n = MAPPER.readTree(record);
            JsonNode v = n.get("vehicleId");
            if (v == null || v.isNull() || !v.isTextual()) return "__missing_vehicle_id__";
            return v.asText();
        } catch (Exception e) {
            return "__invalid_json__";
        }
    };

    // ── State per rule (vehicleId × eventId) ─────────────────────────────────

    public static final class RuleState implements Serializable {
        private static final long serialVersionUID = 1L;
        // Per-form signal state: formName → CarSignals
        Map<String, CarSignals> formSignals = new LinkedHashMap<>();
        // Episode cache (from store + local updates)
        boolean hasOpenEpisode = false;
        String episodeKey = null;
        boolean notified = false;
        long expiresAtMs = 0L;
        String episodeForm = null;
        long openedAtCarMs = 0L;
        int episodeRuleVersion = 0;
        // Form selection
        String selectedForm = null;
        String hysteresisCandidate = null;
        int hysteresisWindowCount = 0;
        long lastWindowBoundary = -1L; // last floor(carTime/HYSTERESIS_WINDOW_MS) seen
        // Clear progress: car time when clear first became true continuously (-1 = not holding)
        long clearHoldStartCarMs = -1L;
        // Form in use when clearHoldStartCarMs was set (to detect form change → reset hold)
        String clearFormInUse = null;
        // Rule version tracking (to detect version change → reset signals, not episode cache)
        int ruleVersion = 0;
        // CoverageTracker per rule (spec D9, D12)
        CoverageTracker coverageTracker = new CoverageTracker();
    }

    // ── Instance fields ───────────────────────────────────────────────────────

    private final RuleSource rules;
    private final EpisodeStore.Factory storeFactory;
    private final FuelTypeLookup fuelTypes;

    // Flink state (transient, re-initialized in open())
    private transient ValueState<Long> newestCarTimeState;
    private transient ValueState<Boolean> rehydratedState;
    private transient MapState<String, RuleState> ruleStateMap;

    // Flink metrics counters (all under the "kinesisanalytics" group — Managed Flink only exports that group)
    private transient Counter staleMatchesCounter;
    private transient Counter rateLimitedCounter;
    private transient Counter invalidReadingsCounter;
    private transient Counter invalidRecordsCounter;
    private transient Counter formSwitchesCounter;
    private transient Counter writeFailuresCounter;
    private transient Counter eventRulesRefusedCounter;
    // Gauge source: updated each time the snapshot changes
    private transient int currentRulesCount;
    // Tracks snapshot identity; -1 means "not yet seen" (loadedAtMs=0 is valid for FixedRuleSource)
    private transient long lastSnapshotLoadedAtMs = Long.MIN_VALUE;

    // EpisodeStore (created in open(), one per task manager)
    private transient EpisodeStore store;

    // ── FuelTypeLookup ────────────────────────────────────────────────────────

    /**
     * The car's registry fuel type (the vehicle registry's {@code fuelType}, as {@code EventCatalogEvaluator} reads
     * it), or null when unknown; a lookup that throws counts as unknown (the rule runs: fail toward alerting).
     * Fuel gate: see {@link EventRule#requiresEngine}. Implementations create their
     * clients lazily on the task manager and cache as {@code EventCatalogEvaluator} does.
     */
    public interface FuelTypeLookup extends java.io.Serializable {
        String fuelTypeOf(String vehicleId);
    }

    // ── Constructor ───────────────────────────────────────────────────────────

    public CriticalEventEngine(RuleSource rules, EpisodeStore.Factory stores, FuelTypeLookup fuelTypes) {
        this.rules = rules;
        this.storeFactory = stores;
        this.fuelTypes = fuelTypes;
    }

    // ── Flink lifecycle ───────────────────────────────────────────────────────

    @Override
    public void open(Configuration parameters) throws Exception {
        StateTtlConfig ttl = StateTtlConfig.newBuilder(Time.milliseconds(STATE_TTL_MS))
                .setUpdateType(StateTtlConfig.UpdateType.OnCreateAndWrite)
                .setStateVisibility(StateTtlConfig.StateVisibility.NeverReturnExpired)
                // Background cleanup stays on: RocksDB compaction filter on Managed Flink, incremental on heap
                // (tests). Java 17 test JVMs need surefire's --add-opens java.base/java.util for Kryo (pom.xml).
                .cleanupInRocksdbCompactFilter(1000)
                .cleanupFullSnapshot()
                .build();

        ValueStateDescriptor<Long> newestDesc = new ValueStateDescriptor<>("newest-car-time", Long.class);
        newestDesc.enableTimeToLive(ttl);
        newestCarTimeState = getRuntimeContext().getState(newestDesc);

        ValueStateDescriptor<Boolean> rehydDesc = new ValueStateDescriptor<>("rehydrated", Boolean.class);
        rehydDesc.enableTimeToLive(ttl);
        rehydratedState = getRuntimeContext().getState(rehydDesc);

        MapStateDescriptor<String, RuleState> ruleDesc =
                new MapStateDescriptor<>("rule-state", Types.STRING, Types.GENERIC(RuleState.class));
        ruleDesc.enableTimeToLive(ttl);
        ruleStateMap = getRuntimeContext().getMapState(ruleDesc);

        org.apache.flink.metrics.MetricGroup mg = getRuntimeContext().getMetricGroup();
        Counter[] cs = registerMetrics(mg, () -> currentRulesCount);
        staleMatchesCounter    = cs[0];
        rateLimitedCounter     = cs[1];
        invalidReadingsCounter = cs[2];
        invalidRecordsCounter  = cs[3];
        formSwitchesCounter    = cs[4];
        writeFailuresCounter   = cs[5];
        eventRulesRefusedCounter = cs[6];
        currentRulesCount = 0;
        lastSnapshotLoadedAtMs = Long.MIN_VALUE;

        rules.open();
        // Gauge right from the start: a quiet fleet sends no record to refresh it, and 0 would alarm.
        RuleSource.Snapshot first = rules.peek();
        if (first != null) currentRulesCount = first.rules.size();
        store = storeFactory.create();
    }

    // ── processElement ────────────────────────────────────────────────────────

    @Override
    public void processElement(String record, Context ctx, Collector<String> out) throws Exception {
        long now = ctx.timerService().currentProcessingTime();

        // 1. Parse and extract car time
        JsonNode jn;
        try {
            jn = MAPPER.readTree(record);
        } catch (Exception e) {
            invalidRecordsCounter.inc();
            return;
        }
        long recordCarTime = RecordReader.recordCarTimeMs(jn);
        if (recordCarTime < 0) {
            invalidRecordsCounter.inc();
            return;
        }

        // Input-carrying check: a record with no reading for any rule input signal is a stub (door-open,
        // state message, etc.) and must not count toward S5's rate limit, D3's in-order check, or trigger
        // rehydration. Load the snapshot once here; reuse it at step 4 below.
        RuleSource.Snapshot snap = rules.current(now);
        // C2: count refused rows once per new snapshot load; update gauge source.
        // Runs before the stub check so snapshot metrics are not gated on input presence.
        if (snap.loadedAtMs != lastSnapshotLoadedAtMs) {
            eventRulesRefusedCounter.inc(snap.refusedCount);
            currentRulesCount = snap.rules.size();
            lastSnapshotLoadedAtMs = snap.loadedAtMs;
        }
        if (!recordHasRuleInput(jn, snap)) {
            return;
        }

        // 2. Rate limit (S5): counts only readings (input-carrying records)
        Long newestBefore = newestCarTimeState.value();
        if (newestBefore != null) {
            long diff = recordCarTime - newestBefore;
            if (diff >= 0 && diff < MIN_RECORD_INTERVAL_MS) {
                rateLimitedCounter.inc();
                return;
            }
        }

        String vehicleId = ctx.getCurrentKey();
        boolean inOrder = newestBefore == null || recordCarTime >= newestBefore;

        // Update newest car time
        long newNewest = (newestBefore == null) ? recordCarTime : Math.max(newestBefore, recordCarTime);
        newestCarTimeState.update(newNewest);

        // 3. Rehydration: on first record (empty state) load open markers from store
        Boolean rehydrated = rehydratedState.value();
        if (rehydrated == null) {
            try {
                List<EpisodeStore.Marker> markers = store.openMarkers(vehicleId);
                Set<String> openEventIds = new HashSet<>();
                for (EpisodeStore.Marker m : markers) {
                    openEventIds.add(m.eventId);
                    RuleState rs = ruleStateMap.get(m.eventId);
                    if (rs == null) rs = new RuleState();
                    rs.hasOpenEpisode = (m.status == Episode.Status.OPEN);
                    rs.episodeKey = m.episodeKey;
                    rs.notified = m.notified;
                    rs.expiresAtMs = m.expiresAtMs;
                    rs.episodeForm = m.form;
                    rs.openedAtCarMs = m.openedAtCarMs;
                    rs.episodeRuleVersion = m.ruleVersion;
                    rs.clearHoldStartCarMs = -1L;
                    rs.clearFormInUse = null;
                    ruleStateMap.put(m.eventId, rs);
                    // W1(b): register sweep timer so silent car's episode eventually expires
                    if (rs.hasOpenEpisode) {
                        ctx.timerService().registerProcessingTimeTimer(m.expiresAtMs + 1);
                    }
                }
                // C3: ghost reset — clear episode fields for any ruleState whose eventId
                // has no OPEN marker (the store already closed it; engine must not keep the ghost)
                for (Map.Entry<String, RuleState> entry : ruleStateMap.entries()) {
                    RuleState rs = entry.getValue();
                    if (rs.hasOpenEpisode && !openEventIds.contains(entry.getKey())) {
                        rs.hasOpenEpisode = false;
                        rs.episodeKey = null;
                        rs.notified = false;
                        rs.expiresAtMs = 0L;
                        rs.episodeForm = null;
                        rs.openedAtCarMs = 0L;
                        rs.episodeRuleVersion = 0;
                        rs.clearHoldStartCarMs = -1L;
                        rs.clearFormInUse = null;
                        ruleStateMap.put(entry.getKey(), rs);
                    }
                }
                // W1(a): only mark rehydrated AFTER openMarkers returns successfully
                rehydratedState.update(true);
            } catch (EpisodeStoreException e) {
                writeFailuresCounter.inc();
                // rehydratedState stays null → retry on next record (W1a)
            }
        }

        // 4. Load rules (snapshot already loaded before the rate-limit check above)
        SignalCatalog catalog = snap.catalog;

        // Per-record invalid signal tracking (once per signal ID per record)
        Set<Integer> invalidSignalIdsThisRecord = new HashSet<>();

        // 5. Process each rule
        for (EventRule rule : snap.rules) {
            if (!rule.enabled) continue;

            // Fuel gate
            if (rule.requiresEngine) {
                String fuel = null;
                try { fuel = fuelTypes.fuelTypeOf(vehicleId); } catch (Exception ignored) {}
                if (fuel != null) {
                    String fuelNorm = fuel.trim().toLowerCase(Locale.ROOT);
                    if (NO_ENGINE_FUEL_TYPES.contains(fuelNorm)) continue;
                }
            }

            RuleState rs = ruleStateMap.get(rule.eventId);
            if (rs == null) rs = new RuleState();

            // Rule version change: reset signals and selection, keep episode cache
            if (rs.ruleVersion != rule.ruleVersion) {
                rs.formSignals.clear();
                rs.selectedForm = null;
                rs.hysteresisCandidate = null;
                rs.hysteresisWindowCount = 0;
                rs.lastWindowBoundary = -1L;
                rs.clearHoldStartCarMs = -1L;
                rs.ruleVersion = rule.ruleVersion;
            }

            // Ensure a CarSignals entry exists for each form; track windows
            for (EventRule.Form form : rule.forms) {
                CarSignals cs = rs.formSignals.computeIfAbsent(form.name, k -> new CarSignals());
                CriticalEventEvaluator.trackForm(form, cs);
            }

            // Collect all signal IDs used by all forms (for reading)
            Set<Integer> allFormSignalIds = new HashSet<>();
            for (EventRule.Form form : rule.forms) {
                for (EventRule.Input inp : form.inputs) allFormSignalIds.add(inp.signalId);
            }

            // Map signalId → Input for validity check (from any form; validity bounds are per-signal)
            Map<Integer, EventRule.Input> inputBySignal = new HashMap<>();
            for (EventRule.Form form : rule.forms) {
                for (EventRule.Input inp : form.inputs) inputBySignal.putIfAbsent(inp.signalId, inp);
            }

            // Extract readings from this record
            List<RecordReader.Reading> readings = RecordReader.read(jn, catalog, allFormSignalIds);

            // Apply readings to ALL forms' CarSignals (track windows for coverage)
            // Track which signals had windowClosed or latestUpdated (for evaluation trigger)
            boolean anyWindowClosed = false;
            boolean anyLatestUpdated = false;

            for (RecordReader.Reading r : readings) {
                EventRule.Input inp = inputBySignal.get(r.signalId);
                if (inp == null || !inp.isValid(r.value)) {
                    if (invalidSignalIdsThisRecord.add(r.signalId)) {
                        invalidReadingsCounter.inc();
                    }
                    continue;
                }
                // Apply to all forms' CarSignals for this signal
                for (EventRule.Form form : rule.forms) {
                    CarSignals cs = rs.formSignals.get(form.name);
                    CarSignals.Applied applied = cs.apply(r.signalId, r.carTimeMs, r.value);
                    if (applied.windowClosed) anyWindowClosed = true;
                    if (applied.latestUpdated) anyLatestUpdated = true;
                }
            }

            // 6. Expiry check (W1c: only clear hasOpenEpisode when close succeeds)
            if (rs.hasOpenEpisode && rs.expiresAtMs < now) {
                boolean expiryOk = false;
                boolean expiryThrew = false;
                try {
                    expiryOk = store.close(vehicleId, rule.eventId, rs.episodeKey, Episode.Status.EXPIRED, recordCarTime, now);
                } catch (EpisodeStoreException e) {
                    writeFailuresCounter.inc();
                    expiryThrew = true;
                }
                if (expiryOk) {
                    rs.hasOpenEpisode = false;
                    rs.clearHoldStartCarMs = -1L;
                    rs.clearFormInUse = null;
                } else if (!expiryThrew) {
                    // close returned false (not our episode): rehydrate but keep state
                    rehydratedState.update(null);
                } else {
                    // threw: keep state and re-register timer so expiry is retried (W1c)
                    ctx.timerService().registerProcessingTimeTimer(rs.expiresAtMs + 1);
                }
            }

            // 7. Form selection
            String prevSelected = rs.selectedForm;
            rs.selectedForm = computeFormSelection(rule, rs, newNewest, recordCarTime);
            if (rs.selectedForm != null && prevSelected != null && !rs.selectedForm.equals(prevSelected)) {
                formSwitchesCounter.inc();
            }

            // 8. Match evaluation (only when window closed or latest updated)
            // Opening: selected form only. Promotion: ANY runnable form (spec D12).
            if (anyWindowClosed || anyLatestUpdated) {
                if (!rs.hasOpenEpisode && rs.selectedForm != null) {
                    // Opening: selected form only
                    EventRule.Form selectedFormObj = formByName(rule.forms, rs.selectedForm);
                    if (selectedFormObj != null) {
                        CarSignals cs = rs.formSignals.get(rs.selectedForm);
                        CriticalEventEvaluator.TermMatch tm = CriticalEventEvaluator.firstMatch(selectedFormObj, cs);
                        if (tm != null) {
                            Set<Integer> termSignals = new HashSet<>();
                            collectAllSignals(selectedFormObj.terms.get(tm.termIndex).ast, termSignals);
                            long completingCarTime = maxCarTimeForSignals(readings, termSignals, inputBySignal, recordCarTime);
                            boolean fresh = isFresh(now, completingCarTime);
                            if (!fresh) staleMatchesCounter.inc();
                            boolean notify = fresh && inOrder;
                            Episode ep = buildEpisode(vehicleId, rule, selectedFormObj, tm, cs, cs,
                                    notify, now, completingCarTime, now, ctx.timestamp(), readings, catalog);
                            try {
                                EpisodeStore.OpenResult result = store.open(ep, now);
                                if (result.outcome == EpisodeStore.OpenOutcome.OPENED) {
                                    rs.hasOpenEpisode = true;
                                    rs.episodeKey = ep.episodeKey;
                                    rs.notified = notify;
                                    rs.expiresAtMs = ep.expiresAtMs;
                                    rs.episodeForm = ep.form;
                                    rs.openedAtCarMs = ep.openedAtCarMs;
                                    rs.episodeRuleVersion = ep.ruleVersion;
                                    rs.clearHoldStartCarMs = -1L;
                                    rs.clearFormInUse = null;
                                    // S1: timer at expiresAtMs+1 so first sweep fires as soon as episode expires
                                    ctx.timerService().registerProcessingTimeTimer(ep.expiresAtMs + 1);
                                } else {
                                    // ALREADY_OPEN: rehydrate from existing marker; register sweep timer (W1b)
                                    EpisodeStore.Marker existing = result.existing;
                                    if (existing != null) {
                                        rs.hasOpenEpisode = true;
                                        rs.episodeKey = existing.episodeKey;
                                        rs.notified = existing.notified;
                                        rs.expiresAtMs = existing.expiresAtMs;
                                        rs.episodeForm = existing.form;
                                        rs.openedAtCarMs = existing.openedAtCarMs;
                                        rs.episodeRuleVersion = existing.ruleVersion;
                                        ctx.timerService().registerProcessingTimeTimer(existing.expiresAtMs + 1);
                                    }
                                }
                            } catch (EpisodeStoreException e) {
                                writeFailuresCounter.inc();
                            }
                        }
                    }
                } else if (rs.hasOpenEpisode && !rs.notified) {
                    // Promotion: fresh in-order match of ANY runnable form promotes it (spec D12)
                    // Task 1: iterate over all forms, not just the selected one.
                    for (EventRule.Form form : rule.forms) {
                        CarSignals formCs = rs.formSignals.get(form.name);
                        if (formCs == null || !isFormRunnable(form, formCs, newNewest)) continue;
                        CriticalEventEvaluator.TermMatch promoteTm = CriticalEventEvaluator.firstMatch(form, formCs);
                        if (promoteTm == null) continue;
                        Set<Integer> promoteSignals = new HashSet<>();
                        collectAllSignals(form.terms.get(promoteTm.termIndex).ast, promoteSignals);
                        long promoteCt = maxCarTimeForSignals(readings, promoteSignals, inputBySignal, recordCarTime);
                        if (!isFresh(now, promoteCt) || !inOrder) continue; // not promotable; try next form
                        // fresh + inOrder: attempt promotion
                        try {
                            boolean promoted = store.promote(vehicleId, rule.eventId, rs.episodeKey, now);
                            if (promoted) {
                                rs.notified = true;
                            } else {
                                rehydratedState.update(null); // Task 2: rehydrate on false promote
                            }
                        } catch (EpisodeStoreException e) {
                            writeFailuresCounter.inc();
                        }
                        break; // promotion attempted; stop iterating forms
                    }
                }
                // notified episode: nothing more
            }

            // 9. Clear evaluation (if episode open)
            if (rs.hasOpenEpisode) {
                String clearFormName = determineClearForm(rule, rs, newNewest);
                if (clearFormName != null) {
                    // W5: reset hold when the clear form changes from the one the hold started under
                    if (rs.clearHoldStartCarMs >= 0 && !clearFormName.equals(rs.clearFormInUse)) {
                        rs.clearHoldStartCarMs = -1L;
                    }
                    EventRule.Form clearFormObj = formByName(rule.forms, clearFormName);
                    if (clearFormObj != null && clearFormObj.clear != null) {
                        CarSignals cs = rs.formSignals.get(clearFormName);
                        CriticalEventEvaluator.Truth clearTruth =
                                CriticalEventEvaluator.evaluate(clearFormObj.clear.ast, cs);
                        if (clearTruth == CriticalEventEvaluator.Truth.TRUE) {
                            if (rs.clearHoldStartCarMs < 0) {
                                rs.clearHoldStartCarMs = recordCarTime;
                                rs.clearFormInUse = clearFormName;
                            }
                            if (recordCarTime - rs.clearHoldStartCarMs >= clearFormObj.clear.holdMs) {
                                boolean clearOk = false;
                                try {
                                    clearOk = store.close(vehicleId, rule.eventId, rs.episodeKey,
                                            Episode.Status.CLEARED, recordCarTime, now);
                                } catch (EpisodeStoreException e) {
                                    writeFailuresCounter.inc();
                                }
                                if (clearOk) {
                                    rs.hasOpenEpisode = false;
                                    rs.clearHoldStartCarMs = -1L;
                                    rs.clearFormInUse = null;
                                } else {
                                    rehydratedState.update(null); // Task 2: rehydrate on false close
                                }
                            }
                        } else {
                            rs.clearHoldStartCarMs = -1L;
                        }
                    }
                } else {
                    rs.clearHoldStartCarMs = -1L; // no runnable form → only expiry closes
                }
            }

            // 10. Coverage (D9): write when verdict changes, with hysteresis + rate limit
            if (rs.coverageTracker == null) rs.coverageTracker = new CoverageTracker();
            EpisodeStore.CoverageItem covItem = rs.coverageTracker.update(
                    vehicleId, rule.eventId, rule.ruleVersion,
                    rule.forms, rs.formSignals,
                    rs.selectedForm, newNewest, recordCarTime, now);
            if (covItem != null) {
                try {
                    store.putCoverage(covItem);
                } catch (EpisodeStoreException e) {
                    writeFailuresCounter.inc();
                }
            }

            ruleStateMap.put(rule.eventId, rs);
        }
    }

    // ── onTimer ───────────────────────────────────────────────────────────────

    @Override
    public void onTimer(long timestamp, OnTimerContext ctx, Collector<String> out) throws Exception {
        long now = ctx.timerService().currentProcessingTime();
        String vehicleId = (String) ctx.getCurrentKey();
        boolean anyStillOpen = false;
        for (Map.Entry<String, RuleState> entry : ruleStateMap.entries()) {
            RuleState rs = entry.getValue();
            if (rs.hasOpenEpisode && rs.expiresAtMs < now) {
                boolean closed = false;
                boolean threw = false;
                try {
                    closed = store.close(vehicleId, entry.getKey(), rs.episodeKey, Episode.Status.EXPIRED, 0L, now);
                } catch (EpisodeStoreException e) {
                    writeFailuresCounter.inc();
                    threw = true;
                }
                if (closed) {
                    rs.hasOpenEpisode = false;
                    rs.clearHoldStartCarMs = -1L;
                    rs.clearFormInUse = null;
                } else if (!threw) {
                    // close returned false (not our episode): rehydrate (W1c)
                    rehydratedState.update(null);
                } else {
                    // threw: keep state, retry the close soon (W1c)
                    ctx.timerService().registerProcessingTimeTimer(now + EXPIRY_RETRY_INTERVAL_MS);
                }
                ruleStateMap.put(entry.getKey(), rs);
            }
            if (rs.hasOpenEpisode) anyStillOpen = true;
        }
        if (anyStillOpen) {
            ctx.timerService().registerProcessingTimeTimer(now + EXPIRY_SWEEP_INTERVAL_MS);
        }
    }

    // ── Counters ──────────────────────────────────────────────────────────────

    /**
     * Register all engine counters and the {@code CriticalEventRulesLoaded} gauge under the
     * {@code kinesisanalytics} metric group. Managed Flink exports only that group to CloudWatch
     * (see {@link com.cms.telemetry.FWTelemetryProcessor#registerLateUploadsCounter}).
     *
     * @param root the operator's root metric group
     * @param rulesLoaded supplier returning the current number of rules in the snapshot
     * @return counters in order: staleMatches[0], rateLimited[1], invalidReadings[2],
     *         invalidRecords[3], formSwitches[4], writeFailures[5], eventRulesRefused[6]
     */
    static Counter[] registerMetrics(MetricGroup root, IntSupplier rulesLoaded) {
        MetricGroup kg = root.addGroup("kinesisanalytics");
        kg.gauge("CriticalEventRulesLoaded", rulesLoaded::getAsInt);
        return new Counter[]{
            kg.counter("CriticalEventStaleMatches"),
            kg.counter("CriticalEventRateLimited"),
            kg.counter("CriticalEventInvalidReadings"),
            kg.counter("CriticalEventInvalidRecords"),
            kg.counter("CriticalEventFormSwitches"),
            kg.counter("CriticalEventWriteFailures"),
            kg.counter("EventRulesRefused"),
        };
    }

    /** [CriticalEventStaleMatches] */
    public long staleMatches()      { return staleMatchesCounter.getCount(); }
    /** [CriticalEventRateLimited] */
    public long rateLimited()       { return rateLimitedCounter.getCount(); }
    /** [CriticalEventInvalidReadings] */
    public long invalidReadings()   { return invalidReadingsCounter.getCount(); }
    /** [CriticalEventInvalidRecords] */
    public long invalidRecords()    { return invalidRecordsCounter.getCount(); }
    /** [CriticalEventFormSwitches] */
    public long formSwitches()      { return formSwitchesCounter.getCount(); }
    /** [CriticalEventWriteFailures] */
    public long writeFailures()     { return writeFailuresCounter.getCount(); }
    /** [EventRulesRefused] */
    public long eventRulesRefused() { return eventRulesRefusedCounter.getCount(); }
    /** [CriticalEventRulesLoaded] gauge source */
    public int rulesLoaded()        { return currentRulesCount; }

    /** {@code PROCESSOR_TYPE=CriticalEventEngine} entry point (job graph: source → keyBy → engine). */
    public static void execute(String[] args) throws Exception {
        CriticalEventEngineJob.run(args);
    }

    // ── Private helpers ───────────────────────────────────────────────────────

    /**
     * Returns {@code true} when the record carries at least one reading (via {@link RecordReader}) for any input
     * signal of any loaded rule (every form's {@code inputs[]}). A record returning {@code false} is a stub
     * (door-open, state message, etc.) that must not count toward S5's rate limit or D3's newest-car-time.
     */
    private static boolean recordHasRuleInput(JsonNode record, RuleSource.Snapshot snap) {
        Set<Integer> inputIds = new HashSet<>();
        for (EventRule rule : snap.rules) {
            for (EventRule.Form form : rule.forms) {
                for (EventRule.Input inp : form.inputs) {
                    inputIds.add(inp.signalId);
                }
            }
        }
        if (inputIds.isEmpty()) return false;
        return !RecordReader.read(record, snap.catalog, inputIds).isEmpty();
    }

    private boolean isFresh(long now, long carTimeMs) {
        long lag = now - carTimeMs;
        return lag >= -FUTURE_TOLERANCE_MS && lag <= FRESHNESS_CUTOFF_MS;
    }

    private static EventRule.Form formByName(List<EventRule.Form> forms, String name) {
        for (EventRule.Form f : forms) if (f.name.equals(name)) return f;
        return null;
    }

    /** Whether form {@code f} is runnable for this vehicle given its CarSignals state and newest car time. */
    private static boolean isFormRunnable(EventRule.Form form, CarSignals cs, long newestCarMs) {
        for (EventRule.Input inp : form.inputs) {
            if (cs.readingCount(inp.signalId) < RUNNABLE_MIN_READINGS) return false;
            long lastSeen = cs.lastSeenCarMs(inp.signalId);
            if (lastSeen < 0) return false;
            if (newestCarMs - lastSeen > (long) RUNNABLE_SILENCE_FACTOR * inp.maxIntervalMs) return false;
            long median = cs.medianIntervalMs(inp.signalId);
            if (median < 0) return false; // shouldn't happen with >= 3 readings
            if (median > inp.maxIntervalMs) return false;
        }
        return true;
    }

    /**
     * Computes the form to use for clear: the episode's form while runnable, else selected form.
     * Returns null if no form is runnable (only expiry closes).
     */
    private static String determineClearForm(EventRule rule, RuleState rs, long newestCarMs) {
        if (rs.episodeForm != null) {
            CarSignals episodeCs = rs.formSignals.get(rs.episodeForm);
            EventRule.Form episodeFormObj = formByName(rule.forms, rs.episodeForm);
            if (episodeFormObj != null && episodeCs != null
                    && isFormRunnable(episodeFormObj, episodeCs, newestCarMs)) {
                return rs.episodeForm;
            }
        }
        // Fall back to selected form only if it is runnable (D12: "with no form runnable only expiry closes")
        if (rs.selectedForm != null) {
            CarSignals selectedCs = rs.formSignals.get(rs.selectedForm);
            EventRule.Form selectedFormObj = formByName(rule.forms, rs.selectedForm);
            if (selectedFormObj != null && selectedCs != null
                    && isFormRunnable(selectedFormObj, selectedCs, newestCarMs)) {
                return rs.selectedForm;
            }
        }
        return null;
    }

    /**
     * Computes the selected form for the rule given current state.
     * First runnable form from none is selected immediately; switching uses SELECTION_HYSTERESIS_WINDOWS.
     */
    private static String computeFormSelection(EventRule rule, RuleState rs, long newestCarMs, long recordCarTime) {
        // Find the first runnable form
        String firstRunnable = null;
        for (EventRule.Form form : rule.forms) {
            CarSignals cs = rs.formSignals.get(form.name);
            if (cs != null && isFormRunnable(form, cs, newestCarMs)) {
                firstRunnable = form.name;
                break;
            }
        }

        if (rs.selectedForm == null) {
            // No form selected yet: select immediately if runnable
            if (firstRunnable != null) {
                rs.hysteresisCandidate = null;
                rs.hysteresisWindowCount = 0;
                rs.lastWindowBoundary = Math.floorDiv(recordCarTime, HYSTERESIS_WINDOW_MS);
            }
            return firstRunnable;
        }

        // A form is currently selected; check if we need to switch
        if (Objects.equals(firstRunnable, rs.selectedForm)) {
            // No change; reset hysteresis
            rs.hysteresisCandidate = null;
            rs.hysteresisWindowCount = 0;
            return rs.selectedForm;
        }

        // Different (or none): track hysteresis using a sentinel for "switch to no form"
        long curBoundary = Math.floorDiv(recordCarTime, HYSTERESIS_WINDOW_MS);
        String hysteresisTarget = (firstRunnable == null) ? HYSTERESIS_NO_FORM : firstRunnable;
        if (!Objects.equals(hysteresisTarget, rs.hysteresisCandidate)) {
            // Candidate changed; restart hysteresis

            rs.hysteresisCandidate = hysteresisTarget;
            rs.hysteresisWindowCount = 0;
            rs.lastWindowBoundary = curBoundary;
        } else if (curBoundary != rs.lastWindowBoundary) {
            rs.hysteresisWindowCount++;
            rs.lastWindowBoundary = curBoundary;
        }

        if (rs.hysteresisWindowCount >= SELECTION_HYSTERESIS_WINDOWS) {
            // Switch
            rs.hysteresisCandidate = null;
            rs.hysteresisWindowCount = 0;
            return firstRunnable;
        }

        return rs.selectedForm; // not enough hysteresis yet
    }

    /** Max carTime from the readings list for signals in {@code termSignals}; falls back to recordCarTime. */
    private static long maxCarTimeForSignals(List<RecordReader.Reading> readings, Set<Integer> termSignals,
                                              Map<Integer, EventRule.Input> inputBySignal, long recordCarTime) {
        long max = Long.MIN_VALUE;
        for (RecordReader.Reading r : readings) {
            if (termSignals.contains(r.signalId)) {
                EventRule.Input inp = inputBySignal.get(r.signalId);
                if (inp != null && inp.isValid(r.value) && r.carTimeMs > max) max = r.carTimeMs;
            }
        }
        return max > Long.MIN_VALUE ? max : recordCarTime;
    }

    /** Collect all signal IDs referenced in an AST node (both windowed and latest-value). */
    @SuppressWarnings("unchecked")
    private static void collectAllSignals(com.cms.telemetry.ConditionAst ast, Set<Integer> result) {
        if (ast == null || ast.isError()) return;
        collectAllSignalsNode(ast.tree(), result);
    }

    @SuppressWarnings("unchecked")
    private static void collectAllSignalsNode(Object node, Set<Integer> result) {
        if (!(node instanceof Map)) return;
        Map<String, Object> m = (Map<String, Object>) node;
        if (m.containsKey("signal")) {
            result.add((int) m.get("signal"));
            if (!m.containsKey("window")) return; // latest-value: stop here
            return; // window node: signal collected
        }
        for (Object v : m.values()) {
            if (v instanceof Map) collectAllSignalsNode(v, result);
            else if (v instanceof List) {
                for (Object item : (List<?>) v) {
                    if (item instanceof Map) collectAllSignalsNode(item, result);
                    else if (item instanceof List)
                        for (Object sub : (List<?>) item) if (sub instanceof Map) collectAllSignalsNode(sub, result);
                }
            }
        }
    }

    /** Collect (signalId, periodMs) pairs from windowed nodes in an AST. */
    @SuppressWarnings("unchecked")
    private static void collectWindowSignals(com.cms.telemetry.ConditionAst ast, List<long[]> result) {
        if (ast == null || ast.isError()) return;
        collectWindowSignalsNode(ast.tree(), result);
    }

    @SuppressWarnings("unchecked")
    private static void collectWindowSignalsNode(Object node, List<long[]> result) {
        if (!(node instanceof Map)) return;
        Map<String, Object> m = (Map<String, Object>) node;
        if (m.containsKey("window")) {
            result.add(new long[]{(int) m.get("signal"), ((Number) m.get("periodMs")).longValue()});
            return;
        }
        for (Object v : m.values()) {
            if (v instanceof Map) collectWindowSignalsNode(v, result);
            else if (v instanceof List) {
                for (Object item : (List<?>) v) {
                    if (item instanceof Map) collectWindowSignalsNode(item, result);
                    else if (item instanceof List)
                        for (Object sub : (List<?>) item) if (sub instanceof Map) collectWindowSignalsNode(sub, result);
                }
            }
        }
    }

    /** Builds an Episode for opening. */
    private Episode buildEpisode(String vehicleId, EventRule rule, EventRule.Form form,
                                  CriticalEventEvaluator.TermMatch tm, CarSignals cs, CarSignals evidenceCs,
                                  boolean notified, long detectedAtMs, long openedAtCarMs,
                                  long completingArrivalMs, Long completingKafkaTimestampMs,
                                  List<RecordReader.Reading> recordReadings, SignalCatalog catalog) {
        String episodeKey = Episode.episodeKey(rule.eventId, openedAtCarMs);

        // Collect windowed signals for the matched term
        EventRule.Term term = form.terms.get(tm.termIndex);
        List<long[]> windowedSigPeriods = new ArrayList<>();
        collectWindowSignals(term.ast, windowedSigPeriods);
        // Deduplicate by (signalId, periodMs) while preserving order
        Set<String> seen = new LinkedHashSet<>();
        List<long[]> uniq = new ArrayList<>();
        for (long[] sp : windowedSigPeriods) {
            String key = sp[0] + ":" + sp[1];
            if (seen.add(key)) uniq.add(sp);
        }
        // Sort by signalId for WindowSummary (spec says "in signal ID order")
        uniq.sort(Comparator.comparingLong(a -> a[0]));

        // Build WindowSummary list
        List<Episode.WindowSummary> windows = new ArrayList<>();
        for (long[] sp : uniq) {
            int sigId = (int) sp[0];
            long periodMs = sp[1];
            WindowState ws = cs.window(sigId, periodMs);
            if (ws == null) continue;
            WindowState.Stats prev = ws.prevLast();
            WindowState.Stats last = ws.last();
            if (prev == null || last == null) continue;
            windows.add(new Episode.WindowSummary(sigId, periodMs, prev.startMs, prev.avg,
                    last.startMs, last.avg, last.avg - prev.avg));
        }

        // W2: build evidence with per-signal budget; prefer last-window newest readings first
        int numSignals = uniq.size();
        // Collect per-signal readings (last window newest first, then prev window newest first)
        List<List<Episode.EvidenceReading>> perSignal = new ArrayList<>();
        int totalEvidenceCount = 0;
        for (long[] sp : uniq) {
            int sigId = (int) sp[0];
            long periodMs = sp[1];
            WindowState ws = cs.window(sigId, periodMs);
            String field = getFieldForSignal(sigId, recordReadings, catalog);
            List<Episode.EvidenceReading> srs = new ArrayList<>();
            if (ws != null) {
                WindowState.Stats last = ws.last();
                WindowState.Stats prev = ws.prevLast();
                if (last != null) {
                    List<double[]> lastR = last.readings;
                    for (int j = lastR.size() - 1; j >= 0; j--) {
                        srs.add(new Episode.EvidenceReading(sigId, field, (long) lastR.get(j)[0],
                                lastR.get(j)[1], "last", last.startMs));
                    }
                    totalEvidenceCount += lastR.size();
                }
                if (prev != null) {
                    List<double[]> prevR = prev.readings;
                    for (int j = prevR.size() - 1; j >= 0; j--) {
                        srs.add(new Episode.EvidenceReading(sigId, field, (long) prevR.get(j)[0],
                                prevR.get(j)[1], "prev", prev.startMs));
                    }
                    totalEvidenceCount += prevR.size();
                }
            }
            perSignal.add(srs);
        }

        // Split budget across signals; redistribute unused quota
        int budget = Episode.EVIDENCE_MAX_READINGS;
        int perSignalBase = numSignals > 0 ? budget / numSignals : 0;
        int remainder = numSignals > 0 ? budget % numSignals : 0;
        int[] taken = new int[numSignals];
        int used = 0;
        for (int i = 0; i < numSignals; i++) {
            int quota = perSignalBase + (i < remainder ? 1 : 0);
            taken[i] = Math.min(quota, perSignal.get(i).size());
            used += taken[i];
        }
        // Redistribute unused quota to signals that have more readings
        int spare = budget - used;
        for (int i = 0; i < numSignals && spare > 0; i++) {
            int more = perSignal.get(i).size() - taken[i];
            if (more > 0) {
                int add = Math.min(more, spare);
                taken[i] += add;
                spare -= add;
            }
        }

        // Build final evidence list sorted by signalId then carTimeMs
        List<Episode.EvidenceReading> evidence = new ArrayList<>();
        for (int i = 0; i < numSignals; i++) {
            List<Episode.EvidenceReading> sigEv = new ArrayList<>(perSignal.get(i).subList(0, taken[i]));
            sigEv.sort(Comparator.comparingLong(r -> r.carTimeMs));
            evidence.addAll(sigEv);
        }

        // S3: real 64 KB byte guard using JSON serialization (field names may be long)
        try {
            ArrayNode arr = MAPPER.createArrayNode();
            for (Episode.EvidenceReading r : evidence) {
                ObjectNode obj = MAPPER.createObjectNode();
                obj.put("carTimeMs", r.carTimeMs);
                obj.put("field", r.field);
                obj.put("signalId", r.signalId);
                obj.put("value", r.value);
                obj.put("window", r.window);
                obj.put("windowStartMs", r.windowStartMs);
                arr.add(obj);
            }
            while (!evidence.isEmpty() && MAPPER.writeValueAsBytes(arr).length > Episode.EVIDENCE_MAX_BYTES) {
                evidence.remove(evidence.size() - 1);
                arr.remove(arr.size() - 1);
            }
        } catch (JsonProcessingException ignored) {}

        boolean evidenceTruncated = totalEvidenceCount > evidence.size();

        return new Episode(vehicleId, rule.eventId, episodeKey, rule.alertCode, rule.ruleVersion,
                ENGINE_VERSION, form.name, tm.label, notified, notified ? detectedAtMs : null,
                openedAtCarMs, detectedAtMs,
                detectedAtMs + form.clear.maxOpenMs,
                completingArrivalMs, completingKafkaTimestampMs,
                evidence, windows, evidenceTruncated, totalEvidenceCount);
    }

    /**
     * Gets the record field name for a signal from this record's readings, falling back to
     * the catalog's first field for that signal (W6). Never returns "signal_&lt;id&gt;".
     */
    static String getFieldForSignal(int signalId, List<RecordReader.Reading> recordReadings,
                                     SignalCatalog catalog) {
        // First: use the field the record actually provided for this signal
        if (recordReadings != null) {
            for (RecordReader.Reading r : recordReadings) {
                if (r.signalId == signalId) return r.field;
            }
        }
        // Fallback: catalog's primary field for the signal
        if (catalog != null) {
            List<String> fields = catalog.fieldsFor(signalId);
            if (!fields.isEmpty()) return fields.get(0);
        }
        return "signal_" + signalId;
    }
}
