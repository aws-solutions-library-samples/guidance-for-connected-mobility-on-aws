// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.cms.telemetry.criticalevents.geofence.ArrivalEvaluator;
import com.cms.telemetry.criticalevents.geofence.FenceAction;
import com.cms.telemetry.criticalevents.geofence.FenceCatalog;
import com.cms.telemetry.criticalevents.geofence.FenceEvaluator;
import com.cms.telemetry.criticalevents.geofence.FenceKeys;
import com.cms.telemetry.criticalevents.geofence.FenceReading;
import com.cms.telemetry.criticalevents.geofence.FenceRow;
import com.cms.telemetry.criticalevents.geofence.FenceRule;
import com.cms.telemetry.criticalevents.geofence.FenceRuleBounds;
import com.cms.telemetry.criticalevents.geofence.FenceSource;
import com.cms.telemetry.criticalevents.geofence.FenceState;
import com.cms.telemetry.criticalevents.geofence.MovedAction;
import com.cms.telemetry.criticalevents.geofence.MovedReading;
import com.cms.telemetry.criticalevents.geofence.VehicleMovedEvaluator;
import com.cms.telemetry.criticalevents.geofence.VehicleMovedState;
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
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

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
 *   <li><b>Rules</b>: {@link RuleSource#current}; disabled rules are skipped. A rule whose {@code powertrains}
 *       ({@link EventRule#powertrains}) excludes the car's known powertrain ({@link PowertrainLookup.Source}) is not
 *       evaluated and its coverage item is written {@code NOT_APPLICABLE}, reason {@code "powertrain <PT>"}; an
 *       unknown powertrain runs the rule. State is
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
    /**
     * Retry delay for an absence FIRE whose store open threw (review C2). Shorter than
     * {@link #EXPIRY_RETRY_INTERVAL_MS}: a retry must land inside {@link #FRESHNESS_CUTOFF_MS} of the completing car
     * time to notify, and freshness decides FIRE vs STALE on each retry, so retries stop by themselves.
     */
    public static final long ABSENCE_RETRY_INTERVAL_MS = 5_000L;
    public static final long COVERAGE_MIN_WRITE_INTERVAL_MS = 5L * 60 * 1000;
    public static final int RUNNABLE_MIN_READINGS = 3;
    public static final int RUNNABLE_SILENCE_FACTOR = 3;
    public static final int SELECTION_HYSTERESIS_WINDOWS = 2;
    public static final String ENGINE_VERSION = "critical-event-engine/1";
    public static final String UID_SOURCE = "critical-event-source";
    public static final String UID_ENGINE = "critical-event-engine";
    /** Stage 2b D6: {@link Episode#trigger} of an episode a car trigger opened. */
    public static final String TRIGGER_CAR = "car";
    /** Campaign name prefix of a car trigger ({@code compile_critical_campaigns.NAME_PREFIX}). */
    public static final String CAR_CAMPAIGN_PREFIX = "cms-critical-";
    /** Geofencing T7.2: the vehicle_moved car trigger's campaign ({@link #carCampaignName} of its event). */
    static final String MOVED_CAR_CAMPAIGN = CAR_CAMPAIGN_PREFIX + "vehicle_moved";
    /** Stripped from an event ID to name its campaign ({@code compile_critical_campaigns.EVENT_ID_PREFIX}). */
    static final String EVENT_ID_PREFIX = "critical_event.";
    /**
     * Sample rate the S14 per-input bound assumes for an input without {@code car_form.sample_interval_ms}: the
     * shortest catalog {@code cycle_ms} ({@code signal_catalog_seed.json}, pinned by
     * {@code CriticalEventEngineCarTriggerTest}). The compiler uses the input's own {@code cycle_ms}, which the engine's
     * catalog doesn't carry; a shorter rate gives a bound at or above the compiled {@code maxSampleCount}.
     */
    static final long CAR_TRIGGER_FLOOR_INTERVAL_MS = 100L;
    /** {@code compile_critical_campaigns.MIN_TRIGGER_INTERVAL_MS}: the trigger interval floor's lower bound. */
    static final long CAR_TRIGGER_MIN_INTERVAL_MS = 1_000L;
    /** A P0 row's history term in {@link #carTriggerMinIntervalMs} is capped at {@link #FRESHNESS_CUTOFF_MS} minus
     *  this margin (review g6 cycle 4 W1). The compiler no longer uses it: since prompt 460 a P0 car campaign's
     *  interval is 1000-2000 ms ({@code compile_critical_campaigns.P0_MAX_TRIGGER_INTERVAL_MS}). */
    static final long CAR_TRIGGER_P0_UPLOAD_MARGIN_MS = 15_000L;
    /** {@link EpisodeStore.UnconfirmedCarTrigger#reason} of a trigger the cloud rule didn't confirm (D6). */
    static final String CAR_TRIGGER_NOT_CONFIRMED_REASON = "cloud rule not TRUE on the uploaded samples";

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
        // Do not add, remove or rename fields: this class is Types.GENERIC (Kryo FieldSerializer, untagged fields),
        // so any change breaks restore of snapshots written by stage 1. New per-rule state goes in its own state
        // (see holdStateMap). RuleStateCompatTest reads stage 1 bytes with this class.
    }

    // ── Instance fields ───────────────────────────────────────────────────────

    private final RuleSource rules;
    private final EpisodeStore.Factory storeFactory;
    /** Stage 2 powertrain gate source (D5); null answer = unknown, the rule runs. */
    private final PowertrainLookup.Source powertrainSource;
    private static final Logger LOG = LoggerFactory.getLogger(CriticalEventEngine.class);
    /** Stage 2 {@code outside_known_places} lookup; null = not configured, such rows never open (fail closed). */
    private final KnownPlaceLookup knownPlaces;
    /** Geofencing (D1, D5): fence list; null = geofencing and vehicle_moved not wired (stage 1/2 engines). */
    private final FenceSource fenceSource;
    /** Geofencing D8 (T4.1c): resolves {@code owner_or_fleet}; null → every such episode gets {@code fleet}. */
    private final FleetTypeLookup fleetTypes;

    /** Ignition (signal 60) and speed (signal 66) for fence speed rules and vehicle_moved (D3, D7). */
    static final int IGNITION_SIGNAL = 60;
    static final int SPEED_SIGNAL = 66;
    /** Alert codes of the fence events and vehicle_moved (the catalog rows' codes, seed_critical_events.py). */
    private static final Map<String, String> FENCE_ALERT_CODES = Map.of(
            "critical_event.geofence_enter", "EVT_GEOFENCE_ENTER",
            "critical_event.geofence_exit", "EVT_GEOFENCE_EXIT",
            "critical_event.geofence_dwell", "EVT_GEOFENCE_DWELL",
            "critical_event.geofence_speed", "EVT_GEOFENCE_SPEEDING",
            "critical_event.geofence_missed_arrival", "EVT_GEOFENCE_MISSED_ARRIVAL",
            VehicleMovedEvaluator.EVENT_ID, "EVT_VEHICLE_MOVED");
    static final String GEOFENCE_SPEED = "critical_event.geofence_speed";

    // Flink state (transient, re-initialized in open())
    private transient ValueState<Long> newestCarTimeState;
    private transient ValueState<Boolean> rehydratedState;
    private transient MapState<String, RuleState> ruleStateMap;
    // Stage 2 hold progress, key "<eventId>#<form>#<termIndex>" (hold rules only). Kept out of RuleState so stage 1
    // rule-state snapshots restore unchanged.
    private transient MapState<String, HoldTracker> holdStateMap;
    // Stage 2b absence progress, key eventId (absence rules only; T6.6b). Out of RuleState for the same reason.
    private transient MapState<String, AbsenceTracker> absenceStateMap;
    // Stage 2b once-per-onset latches, key onsetKey(rule) (rows with once_per_onset_of only; security g6 c1 W1).
    private transient MapState<String, OnsetTracker> onsetStateMap;
    // Stage 2b car triggers (D6, S14), key eventId: the processing time of the last unconfirmed-trigger history write
    // and the unconfirmed triggers throttled since (security t71 c1 W1), and the newest sample car time a confirmed
    // trigger applied (overlapping uploads, c1 W2). Out of RuleState for the same reason.
    private transient MapState<String, Long> carTriggerHistoryAtMap;
    private transient MapState<String, Long> carTriggerHistoryPendingMap;
    private transient MapState<String, Long> carTriggerAppliedMap;
    // The current snapshot's onset key fingerprints (security g6 c3 W1 (b)), set from the snapshot each record or
    // timer reads; a cache of that snapshot only. Gap handling lives in keyed state (c4 W1, see updateOnsets and
    // dropOrphanOnsets): nothing transient decides whether a mark is valid.
    private transient Map<String, String> onsetFingerprints;
    // Car's latest location {lat, lon, carTimeMs} for the known-place check; never written to an episode (S13)
    private transient ValueState<double[]> latestLocationState;
    // Geofencing: per-fence side state (D4, exactly FenceState.descriptor()) and the parked anchor (D7)
    private transient MapState<String, FenceState> fenceStateMap;
    private transient ValueState<VehicleMovedState> movedState;
    /** Missed arrival (T7.1, D6): the car's one arrival timer (the earliest deadline or clear time); null = none. */
    private transient ValueState<Long> arrivalTimerState;
    /**
     * Security g7 c3 S1 (F7.5): the geofence id of the arrival fence whose store call (or an unchecked throw) ended the
     * car's last arrival fire; the next fire starts at the fence after it, so a fence whose write always fails costs
     * the others one fire's delay, not their judgment. Null = start at the first. New in F7.5: a v13 snapshot restores
     * with it empty.
     */
    private transient ValueState<String> arrivalResumeState;
    /** The arrival fences of the fire in progress, for the timer-path guard (F7.5, S3); a cache, never state. */
    private transient List<FenceRow> arrivalFencesThisFire;
    private transient FenceEvaluator fenceEvaluator;
    private transient ArrivalEvaluator arrivalEvaluator;
    private transient VehicleMovedEvaluator movedEvaluator;
    private transient Counter fenceFutureSkippedCounter;
    // Geofencing T4.1b metrics (kinesisanalytics group) and their change trackers
    private transient Counter geofenceRulesRefusedCounter;
    private transient Counter fenceSourceStaleCounter;
    private transient Counter geofenceColdStartUnknownCounter;
    private transient Counter geofenceExcessFencesCounter;
    private transient Counter geofenceAddresseeUnresolvedCounter;
    private transient Counter geofenceFleetUnknownCounter;
    private transient Counter geofenceEvaluationFailedCounter;
    private transient long lastFenceSnapshotLoadedAtMs;
    private transient long lastFenceStaleCount;
    private transient Map<String, List<com.cms.telemetry.criticalevents.geofence.FenceRefusal>> refusalsByFence;
    // Geofencing coverage last written per subject ("<eventId>[@<gf>]" → "STATE|reason"); writes on change only
    private transient MapState<String, String> fenceCoverageMap;
    // Flink metrics counters (all under the "kinesisanalytics" group — Managed Flink only exports that group)
    private transient Counter staleMatchesCounter;
    private transient Counter rateLimitedCounter;
    private transient Counter invalidReadingsCounter;
    private transient Counter invalidRecordsCounter;
    private transient Counter formSwitchesCounter;
    private transient Counter writeFailuresCounter;
    private transient Counter eventRulesRefusedCounter;
    private transient Counter knownPlaceSuppressedCounter;
    private transient Counter knownPlaceUncheckedCounter;
    private transient Counter onsetSuppressedCounter;
    private transient Counter carTriggerNotConfirmedCounter;
    private transient Counter carTriggerUnknownCampaignCounter;
    private transient Counter carTriggerSamplesDroppedCounter;
    private transient Counter carTriggerRefusedCounter;
    private transient Counter carTriggerHistoryThrottledCounter;
    private transient Counter carTriggerHistoryWriteFailuresCounter;
    private transient Counter carTriggerStaleCounter;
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

    /**
     * Stage 1 constructor: the fuel type lookup is adapted to the powertrain gate ({@code electric}/{@code ev}/
     * {@code bev} → {@code EV}, anything else unknown), so a {@code requires_engine} row skips exactly the cars stage 1
     * skipped. No known-place lookup.
     */
    public CriticalEventEngine(RuleSource rules, EpisodeStore.Factory stores, FuelTypeLookup fuelTypes) {
        this(rules, stores, adaptFuelTypes(fuelTypes), null);
    }

    /** Stage 2 constructor. {@code knownPlaces} may be null (then {@code outside_known_places} rows never open). */
    public CriticalEventEngine(RuleSource rules, EpisodeStore.Factory stores, PowertrainLookup.Source powertrains,
                               KnownPlaceLookup knownPlaces) {
        this(rules, stores, powertrains, knownPlaces, null);
    }

    /**
     * Geofencing constructor (T4.1). {@code fences} may be null (no fence or vehicle_moved evaluation). The car's
     * fleet for fleet-scoped fences comes from {@link KnownPlaceLookup#fleetOf} (null lookup → car and all fences). A failed read with no last-known
     * fleet skips fence evaluation for the record (fence-state untouched, counted {@code GeofenceFleetUnknown});
     * {@code vehicle_moved} needs no fleet and still runs.
     */
    public CriticalEventEngine(RuleSource rules, EpisodeStore.Factory stores, PowertrainLookup.Source powertrains,
                               KnownPlaceLookup knownPlaces, FenceSource fences) {
        this(rules, stores, powertrains, knownPlaces, fences, null);
    }

    /**
     * Geofencing constructor with the D8 addressee lookup (T4.1c). {@code fleetTypes} null → an
     * {@code owner_or_fleet} row resolves to {@code fleet} and counts {@code GeofenceAddresseeUnresolved}.
     */
    public CriticalEventEngine(RuleSource rules, EpisodeStore.Factory stores, PowertrainLookup.Source powertrains,
                               KnownPlaceLookup knownPlaces, FenceSource fences, FleetTypeLookup fleetTypes) {
        this.fleetTypes = fleetTypes;
        this.rules = rules;
        this.storeFactory = stores;
        this.powertrainSource = powertrains;
        this.knownPlaces = knownPlaces;
        this.fenceSource = fences;
    }

    private static PowertrainLookup.Source adaptFuelTypes(FuelTypeLookup fuelTypes) {
        if (fuelTypes == null) return vehicleId -> null;
        return vehicleId -> {
            String fuel = fuelTypes.fuelTypeOf(vehicleId);
            if (fuel == null) return null;
            return NO_ENGINE_FUEL_TYPES.contains(fuel.trim().toLowerCase(Locale.ROOT)) ? PowertrainLookup.EV : null;
        };
    }

    // ── Flink lifecycle ───────────────────────────────────────────────────────

    /** F68.2: stops the fence source's reload thread (idempotent; the last snapshot stays readable). */
    @Override
    public void close() throws Exception {
        try {
            if (fenceSource != null) fenceSource.close();
        } finally {
            super.close();
        }
    }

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

        MapStateDescriptor<String, HoldTracker> holdDesc =
                new MapStateDescriptor<>("hold-state", Types.STRING, Types.POJO(HoldTracker.class));
        holdDesc.enableTimeToLive(ttl);
        holdStateMap = getRuntimeContext().getMapState(holdDesc);

        MapStateDescriptor<String, AbsenceTracker> absenceDesc =
                new MapStateDescriptor<>("absence-state", Types.STRING, Types.POJO(AbsenceTracker.class));
        absenceDesc.enableTimeToLive(ttl);
        absenceStateMap = getRuntimeContext().getMapState(absenceDesc);

        MapStateDescriptor<String, OnsetTracker> onsetDesc =
                new MapStateDescriptor<>("onset-state", Types.STRING, Types.POJO(OnsetTracker.class));
        onsetDesc.enableTimeToLive(ttl);
        onsetStateMap = getRuntimeContext().getMapState(onsetDesc);

        MapStateDescriptor<String, Long> ctHistAtDesc =
                new MapStateDescriptor<>("car-trigger-history-at", Types.STRING, Types.LONG);
        ctHistAtDesc.enableTimeToLive(ttl);
        carTriggerHistoryAtMap = getRuntimeContext().getMapState(ctHistAtDesc);
        MapStateDescriptor<String, Long> ctHistPendingDesc =
                new MapStateDescriptor<>("car-trigger-history-pending", Types.STRING, Types.LONG);
        ctHistPendingDesc.enableTimeToLive(ttl);
        carTriggerHistoryPendingMap = getRuntimeContext().getMapState(ctHistPendingDesc);
        MapStateDescriptor<String, Long> ctAppliedDesc =
                new MapStateDescriptor<>("car-trigger-applied", Types.STRING, Types.LONG);
        ctAppliedDesc.enableTimeToLive(ttl);
        carTriggerAppliedMap = getRuntimeContext().getMapState(ctAppliedDesc);

        ValueStateDescriptor<double[]> locDesc = new ValueStateDescriptor<>("latest-location", double[].class);
        locDesc.enableTimeToLive(ttl);
        latestLocationState = getRuntimeContext().getState(locDesc);

        fenceStateMap = getRuntimeContext().getMapState(FenceState.descriptor());
        ValueStateDescriptor<VehicleMovedState> movedDesc =
                new ValueStateDescriptor<>("parked-anchor", Types.POJO(VehicleMovedState.class));
        movedDesc.enableTimeToLive(ttl);
        movedState = getRuntimeContext().getState(movedDesc);
        ValueStateDescriptor<Long> arrivalDesc = new ValueStateDescriptor<>("arrival-timer", Types.LONG);
        arrivalDesc.enableTimeToLive(ttl);
        arrivalTimerState = getRuntimeContext().getState(arrivalDesc);
        ValueStateDescriptor<String> resumeDesc = new ValueStateDescriptor<>("arrival-resume-after", Types.STRING);
        resumeDesc.enableTimeToLive(ttl);
        arrivalResumeState = getRuntimeContext().getState(resumeDesc);
        arrivalEvaluator = new ArrivalEvaluator();
        fenceEvaluator = new FenceEvaluator();
        movedEvaluator = new VehicleMovedEvaluator();

        org.apache.flink.metrics.MetricGroup mg = getRuntimeContext().getMetricGroup();
        Counter[] cs = registerMetrics(mg, () -> currentRulesCount);
        staleMatchesCounter    = cs[0];
        rateLimitedCounter     = cs[1];
        invalidReadingsCounter = cs[2];
        invalidRecordsCounter  = cs[3];
        formSwitchesCounter    = cs[4];
        writeFailuresCounter   = cs[5];
        eventRulesRefusedCounter = cs[6];
        Counter[] cs2 = registerStage2Metrics(mg);
        knownPlaceSuppressedCounter = cs2[0];
        knownPlaceUncheckedCounter  = cs2[1];
        // A once_per_onset_of row's open (or promotion) refused: its latch onset was already alerted (W1). Counted
        // once per (onset, row), not per record: a car parked with the latch held counts 1 per row, not 1 per reading.
        onsetSuppressedCounter = mg.addGroup("kinesisanalytics").counter("CriticalEventOnsetSuppressed");
        Counter[] cs4 = registerCarTriggerMetrics(mg);
        carTriggerNotConfirmedCounter    = cs4[0];
        carTriggerUnknownCampaignCounter = cs4[1];
        carTriggerSamplesDroppedCounter  = cs4[2];
        carTriggerRefusedCounter         = cs4[3];
        carTriggerHistoryThrottledCounter = cs4[4];
        carTriggerHistoryWriteFailuresCounter = cs4[5];
        carTriggerStaleCounter           = cs4[6];
        // Geofencing T4.1a: records dated past now + FUTURE_TOLERANCE_MS kept from the fence/moved evaluators.
        // Metric name may be settled by T4.1b.
        fenceFutureSkippedCounter = mg.addGroup("kinesisanalytics").counter("GeofenceFutureReadingsSkipped");
        Counter[] cs3 = registerGeofenceMetrics(mg);
        geofenceRulesRefusedCounter     = cs3[0];
        fenceSourceStaleCounter         = cs3[1];
        geofenceColdStartUnknownCounter = cs3[2];
        geofenceExcessFencesCounter     = cs3[3];
        geofenceAddresseeUnresolvedCounter = cs3[4];
        geofenceFleetUnknownCounter        = cs3[5];
        geofenceEvaluationFailedCounter    = cs3[6];
        lastFenceSnapshotLoadedAtMs = Long.MIN_VALUE;
        lastFenceStaleCount = 0L;
        refusalsByFence = new HashMap<>();
        MapStateDescriptor<String, String> fenceCovDesc =
                new MapStateDescriptor<>("fence-coverage", Types.STRING, Types.STRING);
        fenceCovDesc.enableTimeToLive(ttl);
        fenceCoverageMap = getRuntimeContext().getMapState(fenceCovDesc);
        currentRulesCount = 0;
        lastSnapshotLoadedAtMs = Long.MIN_VALUE;
        onsetFingerprints = Map.of();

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

        // Latest location (stage 2 known-place check). Read from every record, stubs included: a location-only
        // record is still the car's position. Kept in state only, never on an episode (S13).
        // A record dated past now + FUTURE_TOLERANCE_MS is not taken: it would pin the location until state TTL,
        // since later records only replace a location with car time >= its own (security cycle 1 S1).
        double[] loc = readLocation(jn);
        if (loc != null && recordCarTime - now <= FUTURE_TOLERANCE_MS) {
            double[] prevLoc = latestLocationState.value();
            if (prevLoc == null || recordCarTime >= (long) prevLoc[2]) {
                latestLocationState.update(new double[]{loc[0], loc[1], recordCarTime});
            }
        }

        // Input-carrying check: a record with no reading for any rule input signal is a stub (door-open,
        // state message, etc.) and must not count toward S5's rate limit, D3's in-order check, or trigger
        // rehydration. Load the snapshot once here; reuse it at step 4 below.
        RuleSource.Snapshot snap = rules.current(now);
        onsetFingerprints = snap.onsetFingerprints;
        // Trackers of onset keys no row declares any more are deleted on the car's next record, stubs included (a
        // record whose latch no row reads is a stub): the tracker missed that record, so it can't be trusted when
        // the key comes back (security g6 c4 W1, fails toward alerting).
        dropOrphanOnsets(snap);
        // C2: count refused rows once per new snapshot load; update gauge source.
        // Runs before the stub check so snapshot metrics are not gated on input presence.
        if (snap.loadedAtMs != lastSnapshotLoadedAtMs) {
            eventRulesRefusedCounter.inc(snap.refusedCount);
            currentRulesCount = snap.rules.size();
            lastSnapshotLoadedAtMs = snap.loadedAtMs;
        }
        // Geofencing (D1, D4, D7): fences and vehicle_moved read location, ignition and speed from every record,
        // stubs included (a location-only record still moves the car across a fence).
        // S6: an unexpected failure in geofencing must not take the stage 1/2 rules down for this record. Store
        // failures are checked (EpisodeStoreException) and already handled inside, as the rule loop handles them.
        try {
            evaluateGeofencing(jn, ctx.getCurrentKey(), recordCarTime, now, snap.catalog, ctx);
        } catch (RuntimeException e) {
            geofenceEvaluationFailedCounter.inc();
            // exception class only: no car id, location or message text (S18). The first failure, then every
            // 1000th, so a deterministic bug doesn't log every record (the counter carries the full count).
            long failures = geofenceEvaluationFailedCounter.getCount();
            if (failures == 1 || failures % 1000 == 0) {
                LOG.warn("CriticalEventEngine: geofence evaluation failed ({}, {} so far); stage 1/2 rules continue",
                        e.getClass().getSimpleName(), failures);
            }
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
                // Latch 0s still reach the onset trackers (security g6 c2 S1): a sub-second reset between two crashes
                // ends the alerted onset. 1s only via the full path below.
                reEvaluateSuppressed(updateOnsets(snap, jn, snap.catalog, now, true), ctx.getCurrentKey(), snap,
                        now, ctx);
                // The car is talking: armed absence trackers re-arm (state unchanged, review W1).
                rearmAbsence(snap, ctx.getCurrentKey(), recordCarTime, now, ctx);
                // A car trigger is not dropped by S5 (a burst S14 bounds): its own freshness gate applies and its
                // history write is throttled (security t71 c1 W1). Its scalars stay rate limited as above.
                EventRule ct = carTriggerRule(jn, snap);
                if (ct != null) carTriggerOnly(ctx.getCurrentKey(), ct, jn, recordCarTime, now, ctx, snap.catalog);
                return;
            }
        }

        String vehicleId = ctx.getCurrentKey();
        boolean inOrder = newestBefore == null || recordCarTime >= newestBefore;

        // Update newest car time
        long newNewest = (newestBefore == null) ? recordCarTime : Math.max(newestBefore, recordCarTime);
        newestCarTimeState.update(newNewest);

        // 3. Rehydration: on first record (empty state) load open markers from store
        if (rehydratedState.value() == null) rehydrate(vehicleId, ctx);

        // 4. Load rules (snapshot already loaded before the rate-limit check above)
        SignalCatalog catalog = snap.catalog;

        // Per-record invalid signal tracking (once per signal ID per record)
        Set<Integer> invalidSignalIdsThisRecord = new HashSet<>();

        // 5. Process each rule
        // Absence trackers of rules no longer in the snapshot (removed) are dropped with their timers.
        dropOrphanAbsence(snap, ctx);
        // A late 0 that moved an alerted onset re-runs that onset's suppressed matches (T7.1c, decision 157).
        reEvaluateSuppressed(updateOnsets(snap, jn, catalog, now, false), vehicleId, snap, now, ctx);
        // Car trigger (2b D6): the enabled car_form row this record's campaign names, else null.
        EventRule carTrigger = carTriggerRule(jn, snap);
        for (EventRule rule : snap.rules) {
            if (!rule.enabled) {
                if (isAbsence(rule)) clearAbsence(rule.eventId, ctx);
                continue;
            }

            RuleState rs = ruleStateMap.get(rule.eventId);
            if (rs == null) rs = new RuleState();

            // Powertrain gate (D5; stage 1's requires_engine loads as [ICE, HYBRID]). Unknown → the rule runs.
            if (!rule.powertrains.isEmpty()) {
                String pt = null;
                try { pt = powertrainSource.powertrainOf(vehicleId); } catch (Exception ignored) {}
                if (pt != null && !rule.powertrains.contains(pt)) {
                    if (isAbsence(rule)) clearAbsence(rule.eventId, ctx);
                    if (rs.coverageTracker == null) rs.coverageTracker = new CoverageTracker();
                    EpisodeStore.CoverageItem naItem =
                            rs.coverageTracker.notApplicable(vehicleId, rule, "powertrain " + pt, now);
                    writeCoverage(naItem);
                    ruleStateMap.put(rule.eventId, rs);
                    continue;
                }
            }
            // Hold progress lives in hold-state, not RuleState, so rule-state written by stage 1 restores as is.

            // Rule version change: reset signals and selection, keep episode cache
            if (rs.ruleVersion != rule.ruleVersion) {
                rs.formSignals.clear();
                rs.selectedForm = null;
                rs.hysteresisCandidate = null;
                rs.hysteresisWindowCount = 0;
                rs.lastWindowBoundary = -1L;
                rs.clearHoldStartCarMs = -1L;
                clearHolds(rule.eventId);
                if (isAbsence(rule)) clearAbsence(rule.eventId, ctx);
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
                    rehydratedState.clear();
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

            // 8a. Car trigger re-check (2b D6): the upload's samples on scratch windows, this record's event only.
            // Before step 8 (T7.5b) so the car's own samples label the episode (trigger: car, campaign attributes);
            // the scalars above already went into the live windows. Step 8 then runs as for any record: it meets
            // the episode the re-check opened, or, if the re-check didn't confirm, may open/promote as before.
            if (rule == carTrigger) {
                CarTriggerGate ctGate = carTriggerSamplesIfFresh(rule, jn, catalog, now);
                if (ctGate != null) {
                    recheckCarTrigger(vehicleId, rule, rs, jn, now, ctx, catalog, ctGate,
                            invalidSignalIdsThisRecord);
                }
            }

            // 8. Match evaluation (only when window closed or latest updated)
            // Opening: selected form only. Promotion: ANY runnable form (spec D12).
            // Absence rules (2b, T6.6b): a reading never opens or promotes; every input-carrying record (in order or
            // not) arms or disarms the tracker on the current state at the car's newest car time, and the
            // processing-time timer opens the episode (onTimer).
            if (isAbsence(rule)) {
                feedAbsence(rule, rs, newNewest, newNewest, now, ctx);
            } else if (anyWindowClosed || anyLatestUpdated) {
                if (!rs.hasOpenEpisode && rs.selectedForm != null) {
                    // Opening: selected form only
                    EventRule.Form selectedFormObj = formByName(rule.forms, rs.selectedForm);
                    if (selectedFormObj != null) {
                        CarSignals cs = rs.formSignals.get(rs.selectedForm);
                        CriticalEventEvaluator.TermMatch tm;
                        if (isHold(rule)) {
                            resetHoldsExcept(rule.eventId, selectedFormObj.name);
                            tm = holdMatch(rule.eventId, selectedFormObj, cs, recordCarTime);
                        } else {
                            tm = CriticalEventEvaluator.firstMatch(selectedFormObj, cs);
                        }
                        // outside_known_places: inside a known place, or no way to tell → no episode (fail closed)
                        long completingCarTime = recordCarTime;
                        if (tm != null) {
                            Set<Integer> termSignals = new HashSet<>();
                            collectAllSignals(selectedFormObj.terms.get(tm.termIndex).ast, termSignals);
                            completingCarTime = maxCarTimeForSignals(readings, termSignals, inputBySignal, recordCarTime);
                            openOnMatch(vehicleId, rule, rs, selectedFormObj, tm, cs, completingCarTime, inOrder,
                                    now, ctx, readings, catalog, Episode.TRIGGER_CLOUD, null);
                        }
                    }
                } else if (rs.hasOpenEpisode && !rs.notified) {
                    // Promotion: fresh in-order match of ANY runnable form promotes it (spec D12)
                    // Task 1: iterate over all forms, not just the selected one.
                    // Hold rules: every runnable form's trackers see this evaluation (no skipped FALSE), and only a
                    // completed hold promotes.
                    Map<String, CriticalEventEvaluator.TermMatch> holdMatches = new HashMap<>();
                    if (isHold(rule)) {
                        for (EventRule.Form form : rule.forms) {
                            CarSignals formCs = rs.formSignals.get(form.name);
                            if (formCs == null || !isFormRunnable(form, formCs, newNewest)) continue;
                            CriticalEventEvaluator.TermMatch hm = holdMatch(rule.eventId, form, formCs, recordCarTime);
                            if (hm != null) holdMatches.put(form.name, hm);
                        }
                    }
                    for (EventRule.Form form : rule.forms) {
                        CarSignals formCs = rs.formSignals.get(form.name);
                        if (formCs == null || !isFormRunnable(form, formCs, newNewest)) continue;
                        CriticalEventEvaluator.TermMatch promoteTm = isHold(rule)
                                ? holdMatches.get(form.name)
                                : CriticalEventEvaluator.firstMatch(form, formCs);
                        if (promoteTm == null) continue;
                        Set<Integer> promoteSignals = new HashSet<>();
                        collectAllSignals(form.terms.get(promoteTm.termIndex).ast, promoteSignals);
                        long promoteCt = maxCarTimeForSignals(readings, promoteSignals, inputBySignal, recordCarTime);
                        if (!isFresh(now, promoteCt) || !inOrder) continue; // not promotable; try next form
                        if (onsetSuppresses(rule, now)) break; // latch onset already alerted: never notify again
                        // fresh + inOrder: attempt promotion
                        try {
                            boolean promoted = store.promote(vehicleId, rule.eventId, rs.episodeKey, now);
                            if (promoted) {
                                rs.notified = true;
                                markOnsetAlerted(rule, rs.expiresAtMs, now);
                            } else {
                                rehydratedState.clear(); // Task 2: rehydrate on false promote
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
                                    resetOnset(rule); // the latch cleared: its next onset alerts again
                                } else {
                                    rehydratedState.clear(); // Task 2: rehydrate on false close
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
            writeCoverage(covItem);

            ruleStateMap.put(rule.eventId, rs);
        }
    }

    /**
     * Rehydration (D5): reads the car's OPEN markers into keyed state. Fence subjects ({@code <eventId>@<gf>}) and
     * vehicle_moved get a {@link RuleState} episode cache like any rule (so closes know the episode key and the
     * expiry sweep covers them), and seed {@code fence-state} / {@code parked-anchor} (geofencing D4, D7).
     */
    private void rehydrate(String vehicleId, Context ctx) throws Exception {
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
                        seedGeofenceState(m);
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

    // ── Geofencing (T4.1a) ────────────────────────────────────────────────────

    /**
     * Fences are evaluated only on a list with {@link FenceSource.Status#LOADED} status, parsed with bounds for all
     * five rule types (README-interfaces caller contract, T4.1), and only when the snapshot passed in is itself a good
     * load inside {@link FenceSource#STALE_LIMIT_MS} parsed under all five rule types
     * ({@link FenceSource.Snapshot#evaluableAt}). Otherwise {@code fence-state}
     * is left untouched.
     */
    boolean fencesEvaluable(long now, FenceSource.Snapshot fences) {
        if (fenceSource == null || fences == null) return false;
        // security review f68-2 c1 W1 / c2 W1: the reload thread can publish between current() and these reads, so
        // the snapshot being evaluated must itself be a good load inside the stale limit (never EMPTY, never older
        // than STALE_LIMIT_MS) parsed under all five rule types, not only the source's newest publish.
        if (!fences.evaluableAt(now)) return false;
        // Belt-and-braces (security review f68-2 c3 S1): the snapshot check above is what makes the gate safe; the
        // newest-publish reads below can only shut it.
        FenceRuleBounds b = fenceSource.bounds();
        return fenceSource.status(now) == FenceSource.Status.LOADED && b != null && b.holdsAllRuleTypes();
    }

    /**
     * Feeds the record to {@link FenceEvaluator} (when {@link #fencesEvaluable} and the record has a location) and to
     * {@link VehicleMovedEvaluator} (when it has an ignition reading), and turns their actions into episodes. A
     * record dated more than {@link #FUTURE_TOLERANCE_MS} past now reaches neither (counted): one such reading would
     * freeze {@code fence-state}'s spacing check and the moved hold for that car (security g3 cycle 1 W1).
     */
    private void evaluateGeofencing(JsonNode jn, String vehicleId, long recordCarTime, long now,
                                    SignalCatalog catalog, Context ctx) throws Exception {
        boolean movedTrigger = isMovedCarTrigger(jn);
        if (fenceSource == null) {
            if (movedTrigger) carTriggerUnknownCampaignCounter.inc(); // no geofencing wired: no moved row
            return;
        }
        FenceSource.Snapshot fences = fenceSource.current(now); // due: reloads behind; after an idle gap: loads first
        syncFenceSourceMetrics(fences);
        boolean fencesOn = fencesEvaluable(now, fences);
        double[] loc = readLocation(jn);
        Double ignition = null;
        Double speed = null;
        String speedUnit = null;
        if (catalog != null) {
            for (RecordReader.Reading r : RecordReader.read(jn, catalog, List.of(IGNITION_SIGNAL, SPEED_SIGNAL))) {
                if (r.signalId == IGNITION_SIGNAL) ignition = r.value;
                else speed = r.value;
            }
            speedUnit = catalog.unitOf(SPEED_SIGNAL);
        }
        boolean fenceInput = fencesOn && loc != null;
        // T7.2: a cms-critical-vehicle_moved upload's samples (null: not one, or unknown, refused or stale; counted)
        List<MovedReading> triggerReadings = movedTrigger && recordCarTime - now <= FUTURE_TOLERANCE_MS
                ? movedTriggerReadings(jn, vehicleId, catalog, now) : null;
        boolean movedInput = ignition != null || triggerReadings != null;
        // D5: coverage of the fence list itself, for any car with a location (written on change only)
        if (loc != null && recordCarTime - now <= FUTURE_TOLERANCE_MS) writeFenceListCoverage(vehicleId, fencesOn, now);
        if (!fenceInput && !movedInput) return;
        if (recordCarTime - now > FUTURE_TOLERANCE_MS) {
            fenceFutureSkippedCounter.inc();
            return;
        }
        // W1: fleet unknown (failed read, no last-known) is not "no fleet". Evaluating with no fleet would drop the
        // car's fleet-scoped fences and close their open episodes CLOSED_FENCE_CHANGED, so this record skips fence
        // evaluation (fence-state untouched). vehicle_moved needs no fleet and still runs (review g4 cycle 2 W1).
        String fleetId = null;
        boolean fleetUnknown = false;
        if (fenceInput && knownPlaces != null) {
            try {
                fleetId = knownPlaces.fleetOf(vehicleId);
            } catch (KnownPlaceLookup.FleetUnknownException e) {
                geofenceFleetUnknownCounter.inc();
                fleetUnknown = true;
            }
        }
        if (fleetUnknown && !movedInput) return;
        if (rehydratedState.value() == null) rehydrate(vehicleId, ctx);
        Double lat = loc == null ? null : loc[0];
        Double lng = loc == null ? null : loc[1];
        if (fenceInput && !fleetUnknown) {
            FenceSource.Lookup lookup = fences.lookup(vehicleId, fleetId);
            Map<String, FenceState> states = new HashMap<>();
            for (Map.Entry<String, FenceState> e : fenceStateMap.entries()) states.put(e.getKey(), e.getValue());
            Set<String> before = new HashSet<>(states.keySet());
            Set<String> sideUnknown = new HashSet<>();
            for (FenceRow f : lookup.fences) {
                FenceState st = states.get(f.geofenceId);
                if (st == null || st.getSide() == FenceState.Side.UNKNOWN) sideUnknown.add(f.geofenceId);
            }
            skipDeadlinesSilentPastTtl(lookup.fences, states, now);
            Map<String, Long> trackedBefore = arrivalTrackedSince(lookup.fences, states);
            List<FenceAction> actions = fenceEvaluator.evaluate(
                    new FenceReading(vehicleId, recordCarTime, lat, lng, speed, speedUnit), states, lookup.fences);
            holdTrackedSinceToProcessingTime(lookup.fences, states, trackedBefore, now);
            creditArrival(lookup.fences, states, recordCarTime);
            for (String gf : before) if (!states.containsKey(gf)) fenceStateMap.remove(gf);
            for (Map.Entry<String, FenceState> e : states.entrySet()) fenceStateMap.put(e.getKey(), e.getValue());
            Map<String, FenceRow> byId = new HashMap<>();
            for (FenceRow f : lookup.fences) byId.put(f.geofenceId, f);
            Set<String> opened = new HashSet<>();
            for (FenceAction a : actions) {
                if (a.kind == FenceAction.Kind.OPEN) opened.add(a.geofenceId);
                applyFenceAction(vehicleId, a, byId.get(a.geofenceId), speedUnit, now, ctx);
            }
            // D4 cold start: a side learned with no open marker and no episode (the crossing, if any, is missed)
            for (String gf : sideUnknown) {
                FenceState st = states.get(gf);
                if (st != null && st.getSide() != FenceState.Side.UNKNOWN && !opened.contains(gf))
                    geofenceColdStartUnknownCounter.inc();
            }
            writeFenceNotApplicableCoverage(vehicleId, fences, lookup, fleetId, now);
            scheduleArrival(lookup.fences, now, ctx);
        }
        if (movedInput) {
            VehicleMovedState st = movedState.value();
            if (st == null) st = new VehicleMovedState();
            List<MovedAction> actions = new ArrayList<>();
            // T7.2 (review g7b c1 C1): the upload's samples are judged on their own scratch hold, so the 15 s feed
            // that already started the shared hold can't keep a complete upload from opening. Then the record's own
            // reading, which the evaluator skips when it is at or before a reading already taken.
            int triggerOpenAt = -1;
            int triggerOpenCount = 0;
            if (triggerReadings != null && st.isOpen() && !triggerReadings.isEmpty()) {
                // review g7b c3 W1: an open the engine closed elsewhere (expiry sweep, ghost reset), or past 24 h by
                // the record's car time (its newest sample), is expired first so this upload is judged
                RuleState mrs = ruleStateMap.get(VehicleMovedEvaluator.EVENT_ID);
                boolean closedElsewhere = mrs == null || !mrs.hasOpenEpisode;
                MovedAction ex = movedEvaluator.expireStale(st, recordCarTime, closedElsewhere);
                if (ex != null) actions.add(ex);
            }
            if (triggerReadings != null && !st.isOpen()) {
                VehicleMovedEvaluator.UploadResult up = movedEvaluator.confirmUpload(triggerReadings, st);
                if (up.open != null) {
                    triggerOpenAt = actions.size();
                    triggerOpenCount = up.samples;
                    actions.add(up.open);
                } else {
                    carTriggerNotConfirmedCounter.inc();
                }
            }
            if (ignition != null) {
                actions.addAll(movedEvaluator.evaluate(
                        new MovedReading(vehicleId, recordCarTime, ignition != 0.0, speed, speedUnit, lat, lng), st));
            }
            movedState.update(st); // write back: RocksDB returns a copy
            for (int i = 0; i < actions.size(); i++) {
                MovedAction a = actions.get(i);
                if (a.kind == MovedAction.Kind.OPEN) {
                    // call 52: the catalog row's enabled is the per-type kill switch
                    if (!fenceSource.catalog().enabled(VehicleMovedEvaluator.EVENT_ID)) continue;
                    Map<String, Object> attrs = new LinkedHashMap<>(catalogAttributes(vehicleId, VehicleMovedEvaluator.EVENT_ID));
                    attrs.putAll(a.evidence);
                    String trigger = Episode.TRIGGER_CLOUD;
                    if (i == triggerOpenAt) {
                        trigger = TRIGGER_CAR;
                        attrs.put("campaignSyncId", MOVED_CAR_CAMPAIGN);
                        attrs.put("carTriggerSampleCount", triggerOpenCount);
                    }
                    openEpisode(vehicleId, VehicleMovedEvaluator.EVENT_ID, VehicleMovedEvaluator.EVENT_ID,
                            Episode.episodeKey(VehicleMovedEvaluator.EVENT_ID, a.carTimeMs), a.form, 1,
                            a.carTimeMs, VehicleMovedEvaluator.MAX_OPEN_MS, attrs, movedEvidence(a), now, ctx, null,
                            trigger);
                } else {
                    closeEpisode(vehicleId, VehicleMovedEvaluator.EVENT_ID, Episode.Status.valueOf(a.closeStatus),
                            a.carTimeMs, now);
                }
            }
        }
    }


    /**
     * OPEN → a fence episode (subject {@code <eventId>@<gf>}) when the event's catalog row is enabled (call 52);
     * CLOSE → close it; NOT_APPLICABLE → coverage (an unsupported speed unit).
     */
    private void applyFenceAction(String vehicleId, FenceAction a, FenceRow fence, String speedUnit, long now,
                                  Context ctx) throws Exception {
        String subject = a.subject();
        if (a.kind == FenceAction.Kind.CLOSE) {
            boolean arrivalEntry = MISSED_ARRIVAL_EVENT.equals(a.eventId)
                    && Episode.Status.CLEARED.name().equals(a.closeStatus);
            long closeAt = a.carTimeMs;
            if (arrivalEntry) {
                // review g7 c3 S5: a late-delivered entry never clears before the episode's own deadline
                RuleState rs = ruleStateMap.get(subject);
                if (rs != null && rs.hasOpenEpisode && closeAt < rs.openedAtCarMs) closeAt = rs.openedAtCarMs;
            }
            int r = closeEpisode(vehicleId, subject, Episode.Status.valueOf(a.closeStatus), closeAt, now);
            if (r == CLOSE_THREW && arrivalEntry) {
                // review g7 c2 W2: keep it open locally, due to clear at the entry's car time; the arrival timer
                // retries the clear within ARRIVAL_STORE_RETRY_MS (scheduleArrival sees it as pending work). Only the
                // entry clear: a fence-changed close (edit, delete) is not retried here, as for the other fence
                // events; a missed arrival it leaves open is adopted by the new fence state and cleared at its next
                // window start (adoptLeftoverMissedArrival, review g7 c4 W1).
                FenceState st = fenceStateMap.get(a.geofenceId);
                if (st != null) {
                    st.markOpen(MISSED_ARRIVAL_EVENT);
                    st.setArrivalClearAtMs(closeAt);
                    fenceStateMap.put(a.geofenceId, st);
                }
            }
            return;
        }
        if (a.kind == FenceAction.Kind.NOT_APPLICABLE) {
            putFenceCoverage(vehicleId, subject, fence == null ? 0 : (int) fence.version, fenceRuleType(a.eventId),
                    EpisodeStore.CoverageItem.FormState.NOT_APPLICABLE, a.reason, now);
            return;
        }
        if (a.kind != FenceAction.Kind.OPEN) return;
        if (!fenceSource.catalog().enabled(a.eventId)) return;
        Map<String, Object> attrs = new LinkedHashMap<>(catalogAttributes(vehicleId, a.eventId));
        attrs.put("geofenceId", a.geofenceId);
        attrs.put("fenceName", a.fenceName);
        if (fence != null) attrs.put("fenceVersion", fence.version);
        if (DWELL_EVENT.equals(a.eventId)) {
            // D8 text "In {fence_name} for over {minutes} min": the dwell rule's minutes, as an integer
            Integer minutes = dwellMinutes(fence);
            if (minutes != null) attrs.put("minutes", minutes);
        }
        if (a.activeHours != null) attrs.put("activeHours", a.activeHours);
        if (GEOFENCE_SPEED.equals(a.eventId)) {
            // decision 45: every speeding episode carries the limit (km/h) and the car's speed unit for the wording
            attrs.put("limitKph", speedLimitKph(fence));
            attrs.put("speedUnit", speedUnit);
            if (a.peakSpeedKph != null) attrs.put("peakSpeedKph", a.peakSpeedKph);
        }
        int version = fence == null ? 0 : (int) fence.version;
        openEpisode(vehicleId, subject, a.eventId, FenceKeys.episodeKey(a.eventId, a.geofenceId, a.carTimeMs),
                fenceRuleType(a.eventId), version, a.carTimeMs, STATE_TTL_MS, attrs,
                fenceEvidence(a, fence, fenceStateMap.get(a.geofenceId)), now, ctx);
    }

    // ── Missed arrival (T7.1, spec D6) ────────────────────────────────────────

    static final String MISSED_ARRIVAL_EVENT = ArrivalEvaluator.EVENT_ID;
    static final String EVIDENCE_FENCE_DEADLINE = "geofence.deadline";
    /** A fired arrival timer with the fence list not loaded retries after this (the late fire opens not notified). */
    static final long ARRIVAL_RETRY_INTERVAL_MS = 60_000L;

    /** The car's vehicle-scoped fences with an arrival rule (D3: arrival is refused on fleet and all fences). */
    private static List<FenceRow> arrivalFences(List<FenceRow> fences) {
        List<FenceRow> out = new ArrayList<>();
        if (fences == null) return out;
        for (FenceRow f : fences) {
            if (f.scope == FenceRow.Scope.VEHICLE && ArrivalEvaluator.arrivalRule(f) != null) out.add(f);
        }
        return out;
    }

    /**
     * The car's next arrival timer: the earliest deadline after {@code now} over its arrival fences, or the clear
     * time (the next window's start) of an open missed arrival, whichever is first. One timer per car (D6 timer
     * bound). An open missed arrival with no clear time (rehydrated from its marker) gets one from its deadline (the
     * episode's {@code openedAtCarMs}).
     */
    private Long nextArrivalTimer(List<FenceRow> arrival, long now, String vehicleId) throws Exception {
        Long best = ArrivalEvaluator.earliestDeadlineMs(arrival, now);
        long soon = arrivalRetryAt(arrival, now, vehicleId);
        for (FenceRow f : arrival) {
            FenceState st = fenceStateMap.get(f.geofenceId);
            // a leftover the fence state lost (a fence-changed close that threw) needs no candidate here: its new
            // state has an unjudged previous deadline (pending work), and that fire adopts it
            if (st == null || !st.getOpenEventIds().contains(MISSED_ARRIVAL_EVENT)) continue;
            long clearAt = st.getArrivalClearAtMs();
            if (clearAt == 0L) {
                RuleState rs = ruleStateMap.get(FenceKeys.subject(MISSED_ARRIVAL_EVENT, f.geofenceId));
                if (rs == null || !rs.hasOpenEpisode) continue;
                clearAt = ArrivalEvaluator.clearsAtMs(f, rs.openedAtCarMs);
                st.setArrivalClearAtMs(clearAt);
                fenceStateMap.put(f.geofenceId, st);
            }
            // a clear time already passed is due work (arrivalWorkPending, below): retried at `soon`, never at once
            // (review g7 c1 C1)
            if (clearAt == Long.MAX_VALUE || clearAt <= now) continue;
            if (best == null || clearAt < best) best = clearAt;
        }
        // due work only ever brings the timer earlier: the backoff can be later than the next deadline, which must
        // still fire on time (security g7 c1 W2 fix)
        if (arrivalWorkPending(arrival, now) && (best == null || best > soon)) best = soon;
        return best;
    }

    /**
     * When due arrival work is retried (security g7 c1 W2): {@link #ARRIVAL_STORE_RETRY_MS} while some passed deadline
     * or clear time is within {@link ArrivalEvaluator#NOTIFY_WITHIN_MS} (an open can still notify), else
     * {@link #EXPIRY_RETRY_INTERVAL_MS} plus a per-car offset under a minute, so a store outage costs a car about 12
     * calls an hour, and cars sharing a window don't retry in lockstep.
     */
    private long arrivalRetryAt(List<FenceRow> arrival, long now, String vehicleId) throws Exception {
        for (FenceRow f : arrival) {
            FenceState st = fenceStateMap.get(f.geofenceId);
            if (st == null || st.getFenceVersion() != f.version) continue;
            Long d = ArrivalEvaluator.previousDeadlineMs(f, now);
            if (d != null && d > st.getArrivalDoneDeadlineMs() && now - d <= ArrivalEvaluator.NOTIFY_WITHIN_MS)
                return now + ARRIVAL_STORE_RETRY_MS;
            long clearAt = st.getArrivalClearAtMs();
            if (st.getOpenEventIds().contains(MISSED_ARRIVAL_EVENT) && clearAt != 0L && clearAt <= now
                    && now - clearAt <= ArrivalEvaluator.NOTIFY_WITHIN_MS)
                return now + ARRIVAL_STORE_RETRY_MS;
        }
        return now + EXPIRY_RETRY_INTERVAL_MS + retryOffsetMs(vehicleId);
    }

    /**
     * A car's retry offset in {@code [0, 60 s)}: the id's hash mixed (Fibonacci hashing) so sequential ids
     * ({@code V1}, {@code V2}) spread across the minute instead of 1 ms apart (security g7 c2 S1).
     */
    static long retryOffsetMs(String vehicleId) {
        long mixed = ((long) vehicleId.hashCode()) * 0x9E3779B97F4A7C15L;
        return Math.floorMod(mixed >>> 32, 60_000L);
    }

    /**
     * Arrival work already due (review g7 c2 C): for a fence whose state matches its version, a deadline already
     * passed and not yet judged (an open that threw, or a record processed before the deadline's timer ran), or an
     * open missed arrival whose clear time has passed (a clear that threw, a late entry). While this holds, the
     * record path never moves the arrival timer later, so a car that keeps reporting can't starve the retry.
     */
    private boolean arrivalWorkPending(List<FenceRow> arrival, long now) throws Exception {
        for (FenceRow f : arrival) {
            FenceState st = fenceStateMap.get(f.geofenceId);
            if (st == null || st.getFenceVersion() != f.version) continue;
            Long d = ArrivalEvaluator.previousDeadlineMs(f, now);
            if (d != null && d > st.getArrivalDoneDeadlineMs()) return true;
            long clearAt = st.getArrivalClearAtMs();
            if (st.getOpenEventIds().contains(MISSED_ARRIVAL_EVENT) && clearAt != 0L && clearAt <= now) return true;
        }
        return false;
    }

    /**
     * Sets the car's one arrival timer to {@code next} (null = none), deleting the previous one when it moves. A time
     * at or before {@code now} (a clear time already passed) is floored to {@code now + ARRIVAL_RETRY_INTERVAL_MS},
     * so a timer can never re-fire at once (review g7 c1 C1).
     */
    private void setArrivalTimer(Long next, long now, Context ctx) throws Exception {
        if (next != null && next <= now) next = now + ARRIVAL_RETRY_INTERVAL_MS;
        Long prev = arrivalTimerState.value();
        if (prev != null && !prev.equals(next)) {
            arrivalTimerState.clear();
            deleteSharedTimer(prev, ctx);
        }
        if (next != null) {
            arrivalTimerState.update(next);
            ctx.timerService().registerProcessingTimeTimer(next);
        } else {
            arrivalTimerState.clear();
        }
    }

    /**
     * Deletes a timer unless another part of this car still uses that time (Flink keeps one timer per key and time):
     * an open episode's expiry ({@code expiresAtMs + 1}), the car's sweep time while an episode is open, or an armed
     * absence tracker's timer.
     */
    private void deleteSharedTimer(long ts, Context ctx) throws Exception {
        String vehicleId = (String) ctx.getCurrentKey();
        for (Map.Entry<String, RuleState> e : ruleStateMap.entries()) {
            RuleState o = e.getValue();
            if (o.hasOpenEpisode && (o.expiresAtMs + 1 == ts || isSweepTime(vehicleId, ts))) return;
        }
        for (Map.Entry<String, AbsenceTracker> e : absenceStateMap.entries()) {
            AbsenceTracker o = e.getValue();
            if (o.armed && o.timerProcMs == ts) return;
        }
        ctx.timerService().deleteProcessingTimeTimer(ts);
    }

    /** On a record that evaluated the car's fences: (re)registers the car's arrival timer from its current fences. */
    private void scheduleArrival(List<FenceRow> fences, long now, Context ctx) throws Exception {
        List<FenceRow> arrival = arrivalFences(fences);
        Long prev = arrivalTimerState.value();
        if (arrival.isEmpty() && prev == null) return;
        Long next = nextArrivalTimer(arrival, now, (String) ctx.getCurrentKey());
        // review g7 c2 C: never later while work is due (a pending retry, or a passed deadline whose timer hasn't run)
        if (prev != null && next != null && prev < next && arrivalWorkPending(arrival, now)) return;
        setArrivalTimer(next, now, ctx);
    }

    /**
     * Arrival credit (D6): a counted reading with the side INSIDE credits the window that holds its car time. A
     * reading after a deadline credits a later window, so a late timer still judges the right one.
     */
    private static void creditArrival(List<FenceRow> fences, Map<String, FenceState> states, long carMs) {
        for (FenceRow f : arrivalFences(fences)) ArrivalEvaluator.credit(f, states.get(f.geofenceId), carMs);
    }

    /**
     * A car that comes back after being silent past the state TTL: a deadline passed while its last reading was
     * already older than the TTL is not judged late (call 130's TTL rule; review g7 c2 fix F7.2). Runs before this
     * record's reading updates {@code lastReadingCarMs}.
     */
    private static void skipDeadlinesSilentPastTtl(List<FenceRow> fences, Map<String, FenceState> states, long now) {
        for (FenceRow f : arrivalFences(fences)) {
            FenceState st = states.get(f.geofenceId);
            if (st == null || st.getFenceVersion() != f.version || st.getLastReadingCarMs() == Long.MIN_VALUE) continue;
            Long d = ArrivalEvaluator.previousDeadlineMs(f, now);
            if (d != null && d > st.getArrivalDoneDeadlineMs() && st.getLastReadingCarMs() < d - STATE_TTL_MS) {
                st.setArrivalDoneDeadlineMs(d);
            }
        }
    }

    /** {@code trackedSinceCarMs} of each arrival fence's same-version state before this record (absent = none). */
    private static Map<String, Long> arrivalTrackedSince(List<FenceRow> fences, Map<String, FenceState> states) {
        Map<String, Long> out = new HashMap<>();
        for (FenceRow f : arrivalFences(fences)) {
            FenceState st = states.get(f.geofenceId);
            if (st != null && st.getFenceVersion() == f.version) out.put(f.geofenceId, st.getTrackedSinceCarMs());
        }
        return out;
    }

    /**
     * "Seen before the window" counts from when the engine first saw the car, not the first reading's car time
     * (review g7 c3 W1): a state that starts tracking on this record (new, a new fence version, or restored from v11)
     * is tracked from no earlier than now. A late upload of old readings therefore judges no deadline that passed, or
     * whose window started, before the engine knew the car (call 130's cold start fails quiet).
     */
    private static void holdTrackedSinceToProcessingTime(List<FenceRow> fences, Map<String, FenceState> states,
                                                         Map<String, Long> before, long now) {
        for (FenceRow f : arrivalFences(fences)) {
            FenceState st = states.get(f.geofenceId);
            if (st == null) continue;
            Long b = before.get(f.geofenceId);
            boolean startedNow = b == null || b == Long.MIN_VALUE;
            if (startedNow && st.getTrackedSinceCarMs() != Long.MIN_VALUE && st.getTrackedSinceCarMs() < now) {
                st.setTrackedSinceCarMs(now);
            }
        }
    }

    /**
     * The timer-path guard's deadline (security g7 c3 S3): the earliest arrival deadline after {@code now} over the
     * fire's fences, or null when the fire threw before it had them or the computation throws. Never throws: it runs
     * inside the guard that keeps a data-driven throw from crash-looping the job.
     */
    static Long earliestDeadlineOrNull(List<FenceRow> arrival, long now) {
        if (arrival == null) return null;
        try {
            return ArrivalEvaluator.earliestDeadlineMs(arrival, now);
        } catch (RuntimeException e) {
            return null;
        }
    }

    /** A store failure at an arrival deadline or clear retries after this (inside the 60 s freshness, D6). */
    static final long ARRIVAL_STORE_RETRY_MS = 15_000L;

    /**
     * Fired processing-time timer, arrival part (D6). Runs when the car's arrival timer is due: clears open missed
     * arrivals whose next window has started, judges each fence's latest deadline not yet judged, and registers the
     * next timer. A deadline is judged only when this state saw the car before the window started (a cold start or a
     * fence created mid-window can't know whether the car was inside; nothing opens). The car counts as inside when
     * a counted reading in {@code [start, end]} had the side INSIDE (the window's credit), or its side has been
     * INSIDE since at or before the deadline. A store failure retries after {@link #ARRIVAL_STORE_RETRY_MS}; a car
     * with no location for longer than the state TTL is no longer judged (its timer is dropped until it reports).
     */
    private void arrivalOnTimer(long now, String vehicleId, OnTimerContext ctx) throws Exception {
        if (arrivalTimerState == null) return;
        Long due = arrivalTimerState.value();
        if (due == null || now < due) return;
        if (fenceSource == null) {
            arrivalTimerState.clear();
            return;
        }
        double[] loc = latestLocationState.value();
        if (loc == null || now - (long) loc[2] > STATE_TTL_MS) {
            arrivalTimerState.clear(); // silent past the TTL: the next record re-registers
            return;
        }
        FenceSource.Snapshot fences = fenceSource.current(now); // due: reloads behind; after an idle gap: loads first, so status() is current
        syncFenceSourceMetrics(fences);
        if (!fencesEvaluable(now, fences)) {
            setArrivalTimer(now + ARRIVAL_RETRY_INTERVAL_MS, now, ctx);
            return;
        }
        List<FenceRow> arrival = arrivalFences(fences.byVehicle(vehicleId));
        arrivalFencesThisFire = arrival;
        // security g7 c2 W1: after the first store throw, no more store calls in this fire; the fences not handled
        // stay due work and go in the next retry, so an outage costs one fence's calls per car, not 50.
        // security g7 c3 S1: the fire starts at the fence after the one that threw last, so one fence that always
        // throws can't starve the fences after it (the fence table's load order is the same on every fire)
        boolean storeDown = false;
        int n = arrival.size();
        int first = arrivalStartIndex(arrival);
        String threwAt = null;
        for (int k = 0; k < n; k++) {
            if (storeDown) break;
            FenceRow f = arrival.get((first + k) % n);
            try {
                if (arrivalJudgeFence(vehicleId, f, loc, now, ctx)) {
                    storeDown = true;
                    threwAt = f.geofenceId;
                }
            } catch (RuntimeException e) {
                arrivalResumeState.update(f.geofenceId); // the onTimer guard retries; start after this fence
                throw e;
            }
        }
        if (threwAt != null) {
            arrivalResumeState.update(threwAt);
        } else if (arrivalResumeState.value() != null) {
            arrivalResumeState.clear();
        }
        arrivalTimerState.clear(); // fired; the next one is registered below
        // work still due (a store throw, a clear time passed) comes back from nextArrivalTimer as now + 15 s
        Long next = nextArrivalTimer(arrival, now, vehicleId);
        setArrivalTimer(next, now, ctx);
    }

    /** Where a fire starts (S1): the fence after {@link #arrivalResumeState}'s, or the first when it's gone or unset. */
    private int arrivalStartIndex(List<FenceRow> arrival) throws Exception {
        String after = arrivalResumeState.value();
        if (after == null || arrival.isEmpty()) return 0;
        for (int i = 0; i < arrival.size(); i++) {
            if (after.equals(arrival.get(i).geofenceId)) return (i + 1) % arrival.size();
        }
        return 0;
    }

    /**
     * One arrival fence's part of a fire (see {@link #arrivalOnTimer}): its clear, then its latest deadline not yet
     * judged. Returns true when a store call threw (the fire makes no more store calls).
     */
    private boolean arrivalJudgeFence(String vehicleId, FenceRow f, double[] loc, long now, OnTimerContext ctx)
            throws Exception {
        boolean storeDown = false;
        FenceState st = fenceStateMap.get(f.geofenceId);
        if (st == null || st.getFenceVersion() != f.version) return false; // the next record re-syncs fence-state
        String subject = FenceKeys.subject(MISSED_ARRIVAL_EVENT, f.geofenceId);
        // clear at the next window's start (or a late entry's / failed entry clear's car time)
        adoptLeftoverMissedArrival(f, st, subject, now);
        // a throw stays due (retried in 15 s); the deadline then waits for the clear (review g7 c3 S1)
        boolean clearThrew = clearMissedArrivalIfDue(vehicleId, st, subject, now);
        if (clearThrew) storeDown = true;
        Long deadline = ArrivalEvaluator.previousDeadlineMs(f, now);
        if (!clearThrew && deadline != null && deadline > st.getArrivalDoneDeadlineMs()) {
            long start = ArrivalEvaluator.windowStartMs(f, deadline);
            boolean seenBefore = st.getTrackedSinceCarMs() != Long.MIN_VALUE && st.getTrackedSinceCarMs() <= start;
            boolean done = true;
            if (seenBefore && !st.getOpenEventIds().contains(MISSED_ARRIVAL_EVENT)
                    && fenceSource.catalog().enabled(MISSED_ARRIVAL_EVENT)) {
                boolean inside = ArrivalEvaluator.insideFor(st, deadline);
                Long lastLoc = (long) loc[2];
                Double dist = f.geometry.distanceKm(loc[0], loc[1]) * 1000.0;
                ArrivalEvaluator.Outcome o = arrivalEvaluator.onDeadline(f, deadline, now,
                        inside ? Long.valueOf(deadline) : null, lastLoc, dist);
                if (o.open) {
                    int r = openMissedArrival(vehicleId, f, deadline, o, now, ctx);
                    RuleState rs = ruleStateMap.get(subject);
                    if (r == OPEN_THREW) {
                        storeDown = true;
                        done = false; // store threw: still due, judged again in 15 s
                    } else if (r == OPEN_ALREADY_LOCAL) {
                        // not reached: adoptLeftoverMissedArrival above closes a leftover first. Kept so an
                        // early return is never read as success (review g7 c2 W2): the deadline stays due.
                        done = false;
                    } else if (rs != null && rs.hasOpenEpisode) {
                        st.markOpen(MISSED_ARRIVAL_EVENT);
                        boolean enteredLate = st.getSide() == FenceState.Side.INSIDE
                                && st.getSideSinceCarMs() > deadline;
                        // review g7 c2 W1: an entry confirmed after the deadline but processed before this fire
                        // already passed its ENTERED transition; clear at that entry, as the on-time order would
                        long nextStart = ArrivalEvaluator.clearsAtMs(f, deadline);
                        st.setArrivalClearAtMs(enteredLate ? Math.min(st.getSideSinceCarMs(), nextStart)
                                : nextStart);
                        if (enteredLate && clearMissedArrivalIfDue(vehicleId, st, subject, now)) storeDown = true;
                    }
                }
            }
            if (done) st.setArrivalDoneDeadlineMs(deadline);
        }
        fenceStateMap.put(f.geofenceId, st);
        return storeDown;
    }

    /**
     * A missed arrival still open in the rule state but not in the fence state (a fence-changed close that threw:
     * the new version's state never carried it) is adopted by the fence state, due to clear at its own next window
     * start (now if it has none), so {@link #clearMissedArrivalIfDue} closes it whatever the car does
     * (review g7 c4 W1). CLEARED at its window start is how it would have closed with no fence edit.
     */
    private void adoptLeftoverMissedArrival(FenceRow f, FenceState st, String subject, long now) throws Exception {
        if (st.getOpenEventIds().contains(MISSED_ARRIVAL_EVENT)) return;
        RuleState rs = ruleStateMap.get(subject);
        if (rs == null || !rs.hasOpenEpisode) return;
        long c = ArrivalEvaluator.clearsAtMs(f, rs.openedAtCarMs);
        st.markOpen(MISSED_ARRIVAL_EVENT);
        // MAX_VALUE (no window starts within the search) can't happen for a rule with an active day; now is a guard
        st.setArrivalClearAtMs(c == Long.MAX_VALUE ? now : c);
    }

    /**
     * Closes an open missed arrival CLEARED at its clear time when that time has passed; returns true when the store
     * threw (the caller retries in {@link #ARRIVAL_STORE_RETRY_MS}). "Not ours" (the marker was closed elsewhere)
     * drops the local open state.
     */
    private boolean clearMissedArrivalIfDue(String vehicleId, FenceState st, String subject, long now)
            throws Exception {
        if (!st.getOpenEventIds().contains(MISSED_ARRIVAL_EVENT) || st.getArrivalClearAtMs() == 0L
                || now < st.getArrivalClearAtMs()) return false;
        int r = closeEpisode(vehicleId, subject, Episode.Status.CLEARED, st.getArrivalClearAtMs(), now);
        if (r == CLOSE_THREW) return true;
        if (r == CLOSE_NOT_OURS) { // the marker is no longer OPEN: drop the local open state
            RuleState rs = ruleStateMap.get(subject);
            if (rs != null) {
                rs.hasOpenEpisode = false;
                ruleStateMap.put(subject, rs);
            }
        }
        st.markClosed(MISSED_ARRIVAL_EVENT);
        st.setArrivalClearAtMs(0L);
        return false;
    }

    /** Opens {@code geofence_missed_arrival@<gf>} at the deadline's car time, notified as the outcome says; returns
     *  {@link #openEpisode}'s outcome. */
    private int openMissedArrival(String vehicleId, FenceRow f, long deadline, ArrivalEvaluator.Outcome o,
                                      long now, Context ctx) throws Exception {
        Map<String, Object> attrs = new LinkedHashMap<>(catalogAttributes(vehicleId, MISSED_ARRIVAL_EVENT));
        attrs.put("geofenceId", f.geofenceId);
        attrs.put("fenceName", f.name);
        attrs.put("fenceVersion", f.version);
        FenceRule rule = ArrivalEvaluator.arrivalRule(f);
        attrs.put("arrival", rule.activeHours.label());
        attrs.put("timezone", f.timezone != null ? f.timezone.getId() : "UTC");
        attrs.put("deadlineMs", deadline);
        attrs.put("locationStale", o.evidence.get("locationStale"));
        List<Map<String, Object>> evidence = new ArrayList<>(3);
        Map<String, Object> fe = new LinkedHashMap<>();
        fe.put("kind", EVIDENCE_FENCE);
        fe.put("geofenceId", f.geofenceId);
        fe.put("fenceVersion", f.version);
        evidence.add(fe);
        Map<String, Object> re = new LinkedHashMap<>();
        re.put("kind", EVIDENCE_FENCE_RULE);
        re.put("ruleType", "arrival");
        re.put("params", new java.util.TreeMap<>(rule.params));
        re.put("arrival", rule.activeHours.label());
        re.put("timezone", f.timezone != null ? f.timezone.getId() : "UTC");
        evidence.add(re);
        Map<String, Object> de = new LinkedHashMap<>();
        de.put("kind", EVIDENCE_FENCE_DEADLINE);
        de.putAll(new java.util.TreeMap<>(o.evidence));
        evidence.add(de);
        return openEpisode(vehicleId, o.subject(), MISSED_ARRIVAL_EVENT,
                FenceKeys.episodeKey(MISSED_ARRIVAL_EVENT, f.geofenceId, deadline), "arrival", (int) f.version,
                deadline, STATE_TTL_MS, attrs, evidence, now, ctx, o.notified);
    }

    // ── Geofencing evidence (issue 2026-12-16-geofence-episode-empty-evidence) ──

    static final String EVIDENCE_FENCE = "geofence.fence";
    static final String EVIDENCE_FENCE_RULE = "geofence.rule";
    static final String EVIDENCE_FENCE_READING = "geofence.reading";
    static final String EVIDENCE_MOVED_RULE = "vehicle_moved.rule";
    static final String EVIDENCE_MOVED_READING = "vehicle_moved.reading";

    /**
     * The evidence of a fence OPEN: the fence (id and version), the rule that matched (type, parameters, active
     * hours and the fence's zone when gated) and the completing reading (car time, and per rule type the
     * hysteresis count, the stay's start or the speed hold). Everything is from the reading's car time and the
     * fence row, never processing time, so a replay of the same crossing against an unchanged fence row gives the
     * same entries and two crossings give different ones (a fence edited before a replay changes the hash; the
     * episode write is conditional on {@code episodeKey}, so the first item stays). The hash is unique per vehicle
     * only, as in stage 1: it does not include {@code vehicleId}. No coordinates (S18): the reading's location is
     * not an entry.
     */
    static List<Map<String, Object>> fenceEvidence(FenceAction a, FenceRow fence, FenceState st) {
        List<Map<String, Object>> out = new ArrayList<>(3);
        String type = fenceRuleType(a.eventId);
        Map<String, Object> f = new LinkedHashMap<>();
        f.put("kind", EVIDENCE_FENCE);
        f.put("geofenceId", a.geofenceId);
        if (fence != null) f.put("fenceVersion", fence.version);
        out.add(f);

        FenceRule rule = null;
        if (fence != null) for (FenceRule r : fence.rules) if (type.equals(r.type)) { rule = r; break; }
        Map<String, Object> r = new LinkedHashMap<>();
        r.put("kind", EVIDENCE_FENCE_RULE);
        r.put("ruleType", type);
        if (rule != null) {
            r.put("params", new java.util.TreeMap<>(rule.params));
            if (rule.activeHours != null) {
                r.put("activeHours", rule.activeHours.label());
                r.put("timezone", fence.timezone != null ? fence.timezone.getId() : "UTC");
            }
        }
        out.add(r);

        Map<String, Object> rd = new LinkedHashMap<>();
        rd.put("kind", EVIDENCE_FENCE_READING);
        rd.put("carTimeMs", a.carTimeMs);
        // no "side": S18 keeps the fence side in keyed state only, and ruleType already says which way it crossed
        if ("enter".equals(type) || "exit".equals(type)) {
            rd.put("readingsRequired", FenceState.HYSTERESIS_READINGS);
        } else if ("dwell".equals(type)) {
            if (st != null && st.getSideSinceCarMs() > 0L) rd.put("insideSinceCarMs", st.getSideSinceCarMs());
        } else if ("speed".equals(type)) {
            rd.put("holdMs", FenceEvaluator.SPEED_HOLD_MS);
            if (a.peakSpeedKph != null) rd.put("peakSpeedKph", a.peakSpeedKph);
        }
        out.add(rd);
        return out;
    }

    /**
     * The evidence of a vehicle_moved OPEN: the rule (form, hold, speed and distance thresholds) and the completing
     * reading (car time, ignition off, and the evaluator's peak speed / rounded distance moved). No coordinates.
     */
    static List<Map<String, Object>> movedEvidence(MovedAction a) {
        Map<String, Object> r = new LinkedHashMap<>();
        r.put("kind", EVIDENCE_MOVED_RULE);
        r.put("form", a.form);
        r.put("holdMs", VehicleMovedEvaluator.HOLD_MS);
        r.put("speedThresholdMph", VehicleMovedEvaluator.SPEED_THRESHOLD_MPH);
        r.put("distanceThresholdM", VehicleMovedEvaluator.ANCHOR_DISTANCE_M);
        Map<String, Object> rd = new LinkedHashMap<>();
        rd.put("kind", EVIDENCE_MOVED_READING);
        rd.put("carTimeMs", a.carTimeMs);
        rd.put("ignitionOn", false);
        if (a.evidence != null) rd.putAll(new java.util.TreeMap<>(a.evidence));
        return List.of(r, rd);
    }

    // ── Geofencing T4.1b: catalog attributes, metrics, coverage ──────────────

    /** The five fence event ids, in {@link FenceRuleBounds#RULE_TYPES} order. */
    static final List<String> FENCE_EVENT_IDS = List.of(
            "critical_event.geofence_enter", "critical_event.geofence_exit", "critical_event.geofence_dwell",
            GEOFENCE_SPEED, "critical_event.geofence_missed_arrival");
    static final String BOUNDS_NOT_LOADED_REASON = "fence rule bounds not loaded";
    private static final java.util.regex.Pattern RULE_TYPE_TOKEN = java.util.regex.Pattern.compile("[a-z_]{1,20}");

    /**
     * D8: {@code family}, {@code delivery}, {@code severity} and {@code addressee} from the event's catalog row (no
     * row → only {@code family}). {@code owner_or_fleet} is resolved per car by {@link FleetTypeLookup} to
     * {@code owner} or {@code fleet} (unknown → fleet, counted); the raw value is never written (T4.1c).
     */
    private Map<String, Object> catalogAttributes(String vehicleId, String eventId) {
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("family", com.cms.telemetry.criticalevents.geofence.FenceCatalog.FAMILY);
        com.cms.telemetry.criticalevents.geofence.FenceCatalog.Row row = fenceSource.catalog().row(eventId);
        if (row == null) return m;
        if (row.delivery != null) m.put("delivery", row.delivery);
        if (row.addressee != null) m.put("addressee", resolveAddressee(vehicleId, row.addressee));
        if (row.severity != null) m.put("severity", row.severity);
        return m;
    }

    static final String OWNER_OR_FLEET = "owner_or_fleet";

    /** A catalog addressee as written on the episode: {@code owner_or_fleet} resolved per car, others unchanged. */
    private String resolveAddressee(String vehicleId, String addressee) {
        if (!OWNER_OR_FLEET.equals(addressee)) return addressee;
        FleetTypeLookup.Resolution r = fleetTypes == null ? FleetTypeLookup.UNRESOLVED : fleetTypes.resolve(vehicleId);
        if (r.unresolved) geofenceAddresseeUnresolvedCounter.inc();
        return r.addressee;
    }

    /** FenceSourceStale (failed scans and refused-whole loads) by delta; GeofenceRulesRefused once per load. */
    private void syncFenceSourceMetrics(FenceSource.Snapshot snap) {
        long stale = fenceSource.staleCount() + fenceSource.overCapCount();
        if (stale > lastFenceStaleCount) fenceSourceStaleCounter.inc(stale - lastFenceStaleCount);
        lastFenceStaleCount = stale;
        if (snap.loadedAtMs >= 0 && snap.loadedAtMs != lastFenceSnapshotLoadedAtMs) {
            geofenceRulesRefusedCounter.inc(snap.refusedRuleCount);
            Map<String, List<com.cms.telemetry.criticalevents.geofence.FenceRefusal>> by = new HashMap<>();
            for (com.cms.telemetry.criticalevents.geofence.FenceRefusal r : snap.refusals) {
                if (r.geofenceId != null && r.ruleType != null)
                    by.computeIfAbsent(r.geofenceId, k -> new ArrayList<>()).add(r);
            }
            refusalsByFence = by;
            lastFenceSnapshotLoadedAtMs = snap.loadedAtMs;
        }
    }

    /** D5: the five fence events' coverage is NOT_RECEIVED while the list (or its bounds) is not usable. */
    private void writeFenceListCoverage(String vehicleId, boolean fencesOn, long now) throws Exception {
        EpisodeStore.CoverageItem.FormState state = EpisodeStore.CoverageItem.FormState.RUNNABLE;
        String reason = null;
        if (!fencesOn) {
            state = EpisodeStore.CoverageItem.FormState.NOT_RECEIVED;
            reason = fenceSource.status(now) == FenceSource.Status.LOADED
                    ? BOUNDS_NOT_LOADED_REASON : FenceSource.NOT_RECEIVED_REASON;
        }
        for (String eventId : FENCE_EVENT_IDS) {
            putFenceCoverage(vehicleId, eventId, 0, fenceRuleType(eventId), state, reason, now);
        }
    }

    /**
     * D2 / D3: NOT_APPLICABLE coverage per {@code <eventId>@<gf>} for the car's fences over the 50 cap (counted once
     * per fence when it becomes excess) and for rules refused at load; an entry that no longer applies is written
     * back RUNNABLE. Speed-unit entries (from {@link FenceAction.Kind#NOT_APPLICABLE}) are left as written.
     */
    private void writeFenceNotApplicableCoverage(String vehicleId, FenceSource.Snapshot snap,
                                                 FenceSource.Lookup lookup, String fleetId, long now)
            throws Exception {
        Map<String, String> want = new LinkedHashMap<>();
        Map<String, Long> versions = new HashMap<>();
        Map<String, String> fenceOf = new HashMap<>();
        if (!lookup.notApplicable.isEmpty()) {
            Map<String, FenceRow> rows = new HashMap<>();
            for (FenceRow r : snap.byVehicle(vehicleId)) rows.put(r.geofenceId, r);
            for (FenceRow r : snap.byFleet(fleetId)) rows.put(r.geofenceId, r);
            for (FenceRow r : snap.all()) rows.put(r.geofenceId, r);
            for (String gf : lookup.notApplicable) {
                FenceRow row = rows.get(gf);
                if (row == null) continue;
                for (FenceRule rule : row.rules) {
                    String subject = FenceKeys.subject(rule.eventId(), gf);
                    want.put(subject, FenceSource.OVER_CAP_REASON);
                    versions.put(subject, row.version);
                    fenceOf.put(subject, gf);
                }
            }
        }
        for (FenceRow f : lookup.fences) {
            List<com.cms.telemetry.criticalevents.geofence.FenceRefusal> rs = refusalsByFence.get(f.geofenceId);
            if (rs == null) continue;
            for (com.cms.telemetry.criticalevents.geofence.FenceRefusal r : rs) {
                if (!RULE_TYPE_TOKEN.matcher(r.ruleType).matches()) continue;
                String eventId = new FenceRule(r.ruleType, Map.of(), null).eventId();
                if (eventId == null) eventId = "critical_event.geofence_" + r.ruleType;
                String subject = FenceKeys.subject(eventId, f.geofenceId);
                want.put(subject, r.reason);
                versions.put(subject, f.version);
            }
        }
        Set<String> excessCounted = new HashSet<>();
        for (Map.Entry<String, String> w : want.entrySet()) {
            String subject = w.getKey();
            boolean written = putFenceCoverage(vehicleId, subject, versions.get(subject).intValue(),
                    fenceRuleType(FenceKeys.eventIdOf(subject)), EpisodeStore.CoverageItem.FormState.NOT_APPLICABLE,
                    w.getValue(), now);
            String gf = fenceOf.get(subject);
            if (written && gf != null && excessCounted.add(gf)) geofenceExcessFencesCounter.inc();
        }
        List<String> lapsed = new ArrayList<>();
        for (Map.Entry<String, String> e : fenceCoverageMap.entries()) {
            String key = e.getKey();
            String v = e.getValue();
            if (key.indexOf('@') < 0 || want.containsKey(key) || v == null) continue;
            if (v.startsWith("NOT_APPLICABLE|") && !v.startsWith("NOT_APPLICABLE|speed unit")) lapsed.add(key);
        }
        for (String key : lapsed) {
            putFenceCoverage(vehicleId, key, 0, fenceRuleType(FenceKeys.eventIdOf(key)),
                    EpisodeStore.CoverageItem.FormState.RUNNABLE, null, now);
        }
    }

    /**
     * Writes one fence coverage item when it differs from the last written for {@code subject} (no entry = RUNNABLE,
     * so a healthy car writes nothing). True when written. A failed write counts and is retried on a later record.
     */
    private boolean putFenceCoverage(String vehicleId, String subject, int version, String form,
                                     EpisodeStore.CoverageItem.FormState state, String reason, long now)
            throws Exception {
        String value = state.name() + "|" + (reason == null ? "" : reason);
        String prev = fenceCoverageMap.get(subject);
        if (prev == null && state == EpisodeStore.CoverageItem.FormState.RUNNABLE) return false;
        if (value.equals(prev)) return false;
        EpisodeStore.CoverageItem.FormCoverage fc =
                new EpisodeStore.CoverageItem.FormCoverage(state, reason, Map.of(), Map.of());
        try {
            store.putCoverage(new EpisodeStore.CoverageItem(vehicleId, subject, version,
                    state == EpisodeStore.CoverageItem.FormState.RUNNABLE ? form : null, Map.of(form, fc), now));
        } catch (EpisodeStoreException e) {
            writeFailuresCounter.inc();
            return false;
        }
        fenceCoverageMap.put(subject, value);
        return true;
    }

    static final String DWELL_EVENT = "critical_event.geofence_dwell";

    private static Integer dwellMinutes(FenceRow fence) {
        if (fence == null) return null;
        for (FenceRule r : fence.rules) {
            if ("dwell".equals(r.type)) {
                Double m = r.params.get("minutes");
                // floor: the text says "for over {minutes} min" when the rule fires at the exact value (g4 c2 S2)
                return m == null ? null : (int) Math.floor(m);
            }
        }
        return null;
    }

    private static Double speedLimitKph(FenceRow fence) {
        if (fence == null) return null;
        for (FenceRule r : fence.rules) if ("speed".equals(r.type)) return r.params.get("limit_kph");
        return null;
    }

    /** The D3 rule type of a fence event id, used as the episode's form. */
    static String fenceRuleType(String eventId) {
        String t = eventId.substring(eventId.indexOf("geofence_") + "geofence_".length());
        return "missed_arrival".equals(t) ? "arrival" : t;
    }

    /**
     * Opens a geofencing episode through the store, as a rule match does; the episode cache lives in
     * {@code rule-state} under {@code subject} so closes know the key and the expiry sweep covers it.
     */
    private void openEpisode(String vehicleId, String subject, String eventId, String episodeKey, String form,
                             int ruleVersion, long carTimeMs, long maxOpenMs, Map<String, Object> attrs,
                             List<Map<String, Object>> evidenceFacts, long now, Context ctx) throws Exception {
        openEpisode(vehicleId, subject, eventId, episodeKey, form, ruleVersion, carTimeMs, maxOpenMs, attrs,
                evidenceFacts, now, ctx, null);
    }

    static final int OPEN_DONE = 0;
    static final int OPEN_THREW = 1;
    /** Nothing written: this subject's rule state still holds an earlier open episode (review g7 c2 W2). */
    static final int OPEN_ALREADY_LOCAL = 2;

    /** {@code notifyOverride} null: notify when fresh ({@link #isFresh}); otherwise as given (missed arrival, D6).
     *  Returns one of the {@code OPEN_*} outcomes: {@link #OPEN_THREW} when the store threw (nothing opened; the
     *  caller may retry), {@link #OPEN_ALREADY_LOCAL} when the rule state already holds an open episode. */

    private int openEpisode(String vehicleId, String subject, String eventId, String episodeKey, String form,
                             int ruleVersion, long carTimeMs, long maxOpenMs, Map<String, Object> attrs,
                             List<Map<String, Object>> evidenceFacts, long now, Context ctx, Boolean notifyOverride)
            throws Exception {
        return openEpisode(vehicleId, subject, eventId, episodeKey, form, ruleVersion, carTimeMs, maxOpenMs, attrs,
                evidenceFacts, now, ctx, notifyOverride, Episode.TRIGGER_CLOUD);
    }

    /** As above with the episode's {@code trigger} ({@link Episode#TRIGGER_CLOUD} or {@link #TRIGGER_CAR}, T7.2). */
    private int openEpisode(String vehicleId, String subject, String eventId, String episodeKey, String form,
                             int ruleVersion, long carTimeMs, long maxOpenMs, Map<String, Object> attrs,
                             List<Map<String, Object>> evidenceFacts, long now, Context ctx, Boolean notifyOverride,
                             String trigger) throws Exception {
        RuleState rs = ruleStateMap.get(subject);
        if (rs == null) rs = new RuleState();
        if (rs.hasOpenEpisode) return OPEN_ALREADY_LOCAL;
        boolean notify = notifyOverride != null ? notifyOverride : isFresh(now, carTimeMs);
        if (!notify) staleMatchesCounter.inc();
        Episode ep = new Episode(vehicleId, subject, episodeKey, FENCE_ALERT_CODES.get(eventId), ruleVersion,
                ENGINE_VERSION, form, null, notify, notify ? now : null, carTimeMs, now, now + maxOpenMs, now,
                ctx.timestamp(), List.of(), List.of(), false, 0, trigger, null, null, attrs,
                evidenceFacts);
        try {
            EpisodeStore.OpenResult result = store.open(ep, now);
            EpisodeStore.Marker existing = result.existing;
            if (result.outcome == EpisodeStore.OpenOutcome.OPENED) {
                setOpen(rs, ep.episodeKey, notify, ep.expiresAtMs, form, carTimeMs, ruleVersion);
                ctx.timerService().registerProcessingTimeTimer(ep.expiresAtMs + 1);
            } else if (existing != null) {
                setOpen(rs, existing.episodeKey, existing.notified, existing.expiresAtMs, existing.form,
                        existing.openedAtCarMs, existing.ruleVersion);
                ctx.timerService().registerProcessingTimeTimer(existing.expiresAtMs + 1);
            }
        } catch (EpisodeStoreException e) {
            writeFailuresCounter.inc();
            ruleStateMap.put(subject, rs);
            return OPEN_THREW;
        }
        ruleStateMap.put(subject, rs);
        return OPEN_DONE;
    }

    private static void setOpen(RuleState rs, String key, boolean notified, long expiresAtMs, String form,
                                long openedAtCarMs, int ruleVersion) {
        rs.hasOpenEpisode = true;
        rs.episodeKey = key;
        rs.notified = notified;
        rs.expiresAtMs = expiresAtMs;
        rs.episodeForm = form;
        rs.openedAtCarMs = openedAtCarMs;
        rs.episodeRuleVersion = ruleVersion;
    }

    static final int CLOSE_NOTHING_OPEN = 0;
    static final int CLOSE_CLOSED = 1;
    static final int CLOSE_NOT_OURS = 2;
    static final int CLOSE_THREW = 3;

    /** Closes the subject's open episode; returns one of the {@code CLOSE_*} outcomes. */
    private int closeEpisode(String vehicleId, String subject, Episode.Status status, long carTimeMs, long now)
            throws Exception {
        RuleState rs = ruleStateMap.get(subject);
        if (rs == null || !rs.hasOpenEpisode) return CLOSE_NOTHING_OPEN;
        boolean ok;
        try {
            ok = store.close(vehicleId, subject, rs.episodeKey, status, carTimeMs, now);
        } catch (EpisodeStoreException e) {
            writeFailuresCounter.inc();
            return CLOSE_THREW;
        }
        if (ok) {
            rs.hasOpenEpisode = false;
            ruleStateMap.put(subject, rs);
            return CLOSE_CLOSED;
        }
        rehydratedState.clear(); // not our episode: re-read the markers
        return CLOSE_NOT_OURS;
    }

    /** Rehydration of an OPEN fence or vehicle_moved marker into {@code fence-state} / {@code parked-anchor}. */
    private void seedGeofenceState(EpisodeStore.Marker m) throws Exception {
        // T4.1b: prefer the marker's geofenceId / eventId / fenceVersion attributes; parse the subject for old markers
        Object gfAttr = m.attributes.get("geofenceId");
        Object evAttr = m.attributes.get("eventId");
        Object fvAttr = m.attributes.get("fenceVersion");
        String gf = gfAttr instanceof String ? (String) gfAttr : FenceKeys.geofenceIdOf(m.eventId);
        if (gf != null) {
            String eventId = evAttr instanceof String ? (String) evAttr : FenceKeys.eventIdOf(m.eventId);
            long fenceVersion = fvAttr instanceof Number ? ((Number) fvAttr).longValue() : m.ruleVersion;
            FenceState st = fenceStateMap.get(gf);
            if (st == null) st = FenceState.fromOpenMarker(eventId, fenceVersion);
            else st.markOpen(eventId);
            fenceStateMap.put(gf, st);
        } else if (VehicleMovedEvaluator.EVENT_ID.equals(m.eventId)) {
            VehicleMovedState st = movedState.value();
            if (st == null) st = new VehicleMovedState();
            if (!st.isOpen()) {
                st.setOpen(true);
                st.setOpenedAtCarMs(m.openedAtCarMs);
            }
            movedState.update(st);
        }
    }

    /** [GeofenceFutureReadingsSkipped] */
    public long fenceFutureSkipped() { return fenceFutureSkippedCounter.getCount(); }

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
                    rehydratedState.clear();
                } else {
                    // threw: keep state, retry the close soon (W1c)
                    ctx.timerService().registerProcessingTimeTimer(now + EXPIRY_RETRY_INTERVAL_MS);
                }
                ruleStateMap.put(entry.getKey(), rs);
            }
            if (rs.hasOpenEpisode) anyStillOpen = true;
        }
        if (anyStillOpen) {
            // A per-car deterministic time (review C1): any fired timer (an absence timer too) lands on the same
            // sweep time, which Flink keeps once, so fired timers can't start parallel 24 h chains.
            ctx.timerService().registerProcessingTimeTimer(nextSweepTime(vehicleId, now));
        }
        absenceOnTimer(timestamp, now, vehicleId, ctx);
        arrivalFencesThisFire = null;
        try {
            arrivalOnTimer(now, vehicleId, ctx);
        } catch (RuntimeException e) {
            // security g7 c1 S1: as the record path's S6 guard; the timer is checkpointed, so a data-driven throw
            // would otherwise crash-loop the job. Class only (S18); retried in a minute.
            geofenceEvaluationFailedCounter.inc();
            long failures = geofenceEvaluationFailedCounter.getCount();
            if (failures == 1 || failures % 1000 == 0) {
                LOG.warn("CriticalEventEngine: arrival timer failed ({}, {} so far); stage 1/2 rules continue",
                        e.getClass().getSimpleName(), failures);
            }
            if (arrivalTimerState != null) {
                // security g7 c3 S3: the backoff, but never past the car's next deadline (a one-off throw must not
                // make another fence's deadline open late, notified: false)
                long retry = now + EXPIRY_RETRY_INTERVAL_MS + retryOffsetMs(vehicleId);
                Long deadline = earliestDeadlineOrNull(arrivalFencesThisFire, now);
                setArrivalTimer(deadline != null && deadline < retry ? deadline : retry, now, ctx);
            }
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

    /**
     * Stage 2 counters, under {@code kinesisanalytics} like {@link #registerMetrics}: [0]
     * {@code CriticalEventKnownPlaceSuppressed} (a match inside a known place, no episode), [1]
     * {@code CriticalEventKnownPlaceUnchecked} (a match on an {@code outside_known_places} row with no location, a
     * stale location or no lookup, no episode: fail closed).
     */
    static Counter[] registerStage2Metrics(MetricGroup root) {
        MetricGroup kg = root.addGroup("kinesisanalytics");
        return new Counter[]{
            kg.counter("CriticalEventKnownPlaceSuppressed"),
            kg.counter("CriticalEventKnownPlaceUnchecked"),
        };
    }

    /**
     * Geofencing counters (T4.1b), under {@code kinesisanalytics}: [0] {@code GeofenceRulesRefused} (fence rules
     * refused by a fence load, D3; counted once per load), [1] {@code FenceSourceStale} (failed fence or rules scans,
     * D5), [2] {@code GeofenceColdStartUnknown} (a car's side of a fence learned with no open marker, no episode,
     * D4), [3] {@code GeofenceExcessFences} (a fence becoming over the 50-per-car cap for a car, D2), [4]
     * {@code GeofenceAddresseeUnresolved} (an {@code owner_or_fleet} episode opened with the car's fleetType unknown
     * or unreadable, so addressed to {@code fleet}, D8/T4.1c).
     */
    static Counter[] registerGeofenceMetrics(MetricGroup root) {
        MetricGroup kg = root.addGroup("kinesisanalytics");
        return new Counter[]{
            kg.counter("GeofenceRulesRefused"),
            kg.counter("FenceSourceStale"),
            kg.counter("GeofenceColdStartUnknown"),
            kg.counter("GeofenceExcessFences"),
            kg.counter("GeofenceAddresseeUnresolved"),
            kg.counter("GeofenceFleetUnknown"),
            kg.counter("GeofenceEvaluationFailed"),
        };
    }

    /**
     * Car trigger counters (2b D6, S14), under {@code kinesisanalytics}: [0] {@code CarTriggerNotConfirmed} (a car
     * trigger the cloud rule didn't confirm on its samples; never notified), [1] {@code CarTriggerUnknownCampaign}
     * (a {@code cms-critical-*} record naming no enabled {@code car_form} row; no re-check), [2]
     * {@code CarTriggerSamplesDropped} (samples dropped from a trigger: over the per-input bound, NaN/infinite, more
     * than {@link #FUTURE_TOLERANCE_MS} in the future, or a same-time duplicate within a field), [3]
     * {@code CarTriggerRefused} (a trigger whose row gives no sample bound, or whose rule type has no re-check), [4]
     * {@code CarTriggerHistoryThrottled} (an unconfirmed trigger re-checked and counted, its history write skipped:
     * the same car and event wrote one less than {@link #carTriggerMinIntervalMs} of processing time before), [5]
     * {@code CarTriggerHistoryWriteFailures} (the unconfirmed trigger's history item not written; not retried), [6]
     * {@code CarTriggerStale} (a trigger whose newest kept input sample that passes {@link EventRule.Input#isValid}
     * is more than {@link #FRESHNESS_CUTOFF_MS} old, or that keeps no valid input sample; refused before the
     * re-check, nothing written. The {@link #FUTURE_TOLERANCE_MS}-ahead arm is a defensive bound that
     * {@link RecordReader#readSamples} already enforces).
     */
    static Counter[] registerCarTriggerMetrics(MetricGroup root) {
        MetricGroup kg = root.addGroup("kinesisanalytics");
        return new Counter[]{
            kg.counter("CarTriggerNotConfirmed"),
            kg.counter("CarTriggerUnknownCampaign"),
            kg.counter("CarTriggerSamplesDropped"),
            kg.counter("CarTriggerRefused"),
            kg.counter("CarTriggerHistoryThrottled"),
            kg.counter("CarTriggerHistoryWriteFailures"),
            kg.counter("CarTriggerStale"),
        };
    }

    public long carTriggerNotConfirmed()    { return carTriggerNotConfirmedCounter.getCount(); }
    public long carTriggerUnknownCampaign() { return carTriggerUnknownCampaignCounter.getCount(); }
    public long carTriggerSamplesDropped()  { return carTriggerSamplesDroppedCounter.getCount(); }
    public long carTriggerRefused()         { return carTriggerRefusedCounter.getCount(); }
    public long carTriggerHistoryThrottled() { return carTriggerHistoryThrottledCounter.getCount(); }
    public long carTriggerStale()           { return carTriggerStaleCounter.getCount(); }
    public long carTriggerHistoryWriteFailures() { return carTriggerHistoryWriteFailuresCounter.getCount(); }

    /** [GeofenceFleetUnknown] */
    public long geofenceFleetUnknown() { return geofenceFleetUnknownCounter.getCount(); }
    /** [GeofenceEvaluationFailed] */
    public long geofenceEvaluationFailed() { return geofenceEvaluationFailedCounter.getCount(); }
    /** [GeofenceAddresseeUnresolved] */
    public long geofenceAddresseeUnresolved() { return geofenceAddresseeUnresolvedCounter.getCount(); }
    /** [GeofenceRulesRefused] */
    public long geofenceRulesRefused() { return geofenceRulesRefusedCounter.getCount(); }
    /** [FenceSourceStale] */
    public long fenceSourceStale() { return fenceSourceStaleCounter.getCount(); }
    /** [GeofenceColdStartUnknown] */
    public long geofenceColdStartUnknown() { return geofenceColdStartUnknownCounter.getCount(); }
    /** [GeofenceExcessFences] */
    public long geofenceExcessFences() { return geofenceExcessFencesCounter.getCount(); }

    /** [CriticalEventKnownPlaceSuppressed] */
    public long knownPlaceSuppressed() { return knownPlaceSuppressedCounter.getCount(); }
    /** [CriticalEventKnownPlaceUnchecked] */
    public long knownPlaceUnchecked()  { return knownPlaceUncheckedCounter.getCount(); }
    /** [CriticalEventOnsetSuppressed] suppressed opens/promotions, once per (latch onset, row). */
    public long onsetSuppressed()      { return onsetSuppressedCounter.getCount(); }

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

    private void writeCoverage(EpisodeStore.CoverageItem item) {
        if (item == null) return;
        try {
            store.putCoverage(item);
        } catch (EpisodeStoreException e) {
            writeFailuresCounter.inc();
        }
    }

    private static boolean isHold(EventRule rule) {
        return EventRule.RULE_TYPE_HOLD.equals(rule.ruleType);
    }

    private static boolean isAbsence(EventRule rule) {
        return EventRule.RULE_TYPE_ABSENCE.equals(rule.ruleType);
    }

    /**
     * Absence rules (2b, spec D3, T6.6b): feeds one input-carrying record (in order, out of order, or rate-limited:
     * any of them is the car talking, decision 141 / review W1) to the rule's {@link AbsenceTracker}. The single
     * term is evaluated on the car's current signal state as a condition rule's is; TRUE arms a processing-time
     * timer at {@code now + absence_ms} with {@code lastTrueCarMs = carMs}, anything else disarms. Not TRUE (so
     * disarmed) while the rule's own episode is open (it could not fire; review C1), or when a term input was not
     * seen for more than {@code RUNNABLE_SILENCE_FACTOR * max_interval_ms} before {@code newestCarMs} (stage 1's
     * runnable silence rule, review W2). Stage 1's 3-reading minimum is not applied: one crash reading right
     * before silence must alert. The previous timer is deleted (see {@link #deleteAbsenceTimer}); no episode
     * opens here.
     */
    private void feedAbsence(EventRule rule, RuleState rs, long carMs, long newestCarMs, long now, Context ctx)
            throws Exception {
        EventRule.Form form = rule.forms.get(0);
        CarSignals cs = rs.formSignals.get(form.name);
        CriticalEventEvaluator.Truth truth = cs == null || rs.hasOpenEpisode
                ? CriticalEventEvaluator.Truth.UNDEFINED
                : CriticalEventEvaluator.evaluate(form.terms.get(0).ast, cs);
        if (truth == CriticalEventEvaluator.Truth.TRUE && anyInputSilent(form, cs, newestCarMs)) {
            truth = CriticalEventEvaluator.Truth.UNDEFINED;
        }
        AbsenceTracker t = absenceStateMap.get(rule.eventId);
        if (t == null) {
            if (truth != CriticalEventEvaluator.Truth.TRUE) return; // nothing armed, nothing to disarm
            t = new AbsenceTracker();
        }
        long next = t.onReading(truth, carMs, now, form.absenceMs);
        long prev = t.previousTimer();
        absenceStateMap.put(rule.eventId, t); // write back: RocksDB returns a copy
        if (prev != -1L && prev != next) deleteAbsenceTimer(prev, rule.eventId, ctx);
        if (next != -1L) ctx.timerService().registerProcessingTimeTimer(next);
    }

    /** Stage 1's runnable silence half: an input never seen, or not seen for > factor × its max interval. */
    private static boolean anyInputSilent(EventRule.Form form, CarSignals cs, long newestCarMs) {
        for (EventRule.Input inp : form.inputs) {
            long lastSeen = cs.lastSeenCarMs(inp.signalId);
            if (lastSeen < 0) return true;
            if (newestCarMs - lastSeen > (long) RUNNABLE_SILENCE_FACTOR * inp.maxIntervalMs) return true;
        }
        return false;
    }

    /**
     * A rate-limited input-carrying record (review W1): the car is talking, so each armed tracker of an enabled
     * absence rule re-arms on the current state (the record itself is not applied, as S5 requires). A tracker whose
     * rule changed version or is gated out by powertrain is cleared.
     */
    private void rearmAbsence(RuleSource.Snapshot snap, String vehicleId, long carMs, long now, Context ctx)
            throws Exception {
        if (absenceStateMap.isEmpty()) return;
        for (EventRule rule : snap.rules) {
            if (!isAbsence(rule)) continue;
            AbsenceTracker t = absenceStateMap.get(rule.eventId);
            if (t == null || !t.armed) continue;
            RuleState rs = ruleStateMap.get(rule.eventId);
            if (!rule.enabled || rs == null || rs.ruleVersion != rule.ruleVersion || gatedOut(rule, vehicleId)) {
                clearAbsence(rule.eventId, ctx);
                continue;
            }
            feedAbsence(rule, rs, carMs, carMs, now, ctx);
        }
    }

    /** The powertrain gate (D5): true when the car's powertrain is known and not in the row's list. */
    private boolean gatedOut(EventRule rule, String vehicleId) {
        if (rule.powertrains.isEmpty()) return false;
        String pt = null;
        try { pt = powertrainSource.powertrainOf(vehicleId); } catch (Exception ignored) {}
        return pt != null && !rule.powertrains.contains(pt);
    }

    /**
     * Deletes an absence timer unless another timer of this car has the same time (Flink keeps one timer per key
     * and time): an open episode's expiry timer ({@code expiresAtMs + 1}), the car's sweep time while an episode is
     * open ({@link #nextSweepTime}), or another armed absence tracker's timer. Every other absence timer is deleted,
     * so a car that keeps reporting while an episode is open holds one absence timer per rule (review C1).
     */
    private void deleteAbsenceTimer(long ts, String selfEventId, Context ctx) throws Exception {
        String vehicleId = (String) ctx.getCurrentKey();
        for (Map.Entry<String, RuleState> e : ruleStateMap.entries()) {
            RuleState o = e.getValue();
            if (o.hasOpenEpisode && (o.expiresAtMs + 1 == ts || isSweepTime(vehicleId, ts))) return;
        }
        for (Map.Entry<String, AbsenceTracker> e : absenceStateMap.entries()) {
            if (e.getKey().equals(selfEventId)) continue;
            AbsenceTracker o = e.getValue();
            if (o.armed && o.timerProcMs == ts) return;
        }
        if (arrivalTimerState != null) {
            Long arrival = arrivalTimerState.value();
            if (arrival != null && arrival == ts) return; // the car's arrival timer (T7.1)
        }
        ctx.timerService().deleteProcessingTimeTimer(ts);
    }

    /**
     * The car's next expiry-sweep time after {@code now}: a fixed per-car phase every
     * {@link #EXPIRY_SWEEP_INTERVAL_MS} (spread over the day by the vehicle id's hash), so every fired timer that
     * re-registers the sweep registers the same time and Flink keeps one.
     */
    static long nextSweepTime(String vehicleId, long now) {
        long phase = Math.floorMod((long) vehicleId.hashCode(), EXPIRY_SWEEP_INTERVAL_MS);
        return now - Math.floorMod(now - phase, EXPIRY_SWEEP_INTERVAL_MS) + EXPIRY_SWEEP_INTERVAL_MS;
    }

    static boolean isSweepTime(String vehicleId, long ts) {
        long phase = Math.floorMod((long) vehicleId.hashCode(), EXPIRY_SWEEP_INTERVAL_MS);
        return Math.floorMod(ts - phase, EXPIRY_SWEEP_INTERVAL_MS) == 0L;
    }

    /** Drops a rule's absence tracker and its timer (rule disabled, removed, gated out, or version changed). */
    private void clearAbsence(String eventId, Context ctx) throws Exception {
        AbsenceTracker t = absenceStateMap.get(eventId);
        if (t == null) return;
        absenceStateMap.remove(eventId);
        if (t.armed) deleteAbsenceTimer(t.timerProcMs, eventId, ctx);
    }

    /** Clears the trackers of absence rules that are no longer in the snapshot. */
    private void dropOrphanAbsence(RuleSource.Snapshot snap, Context ctx) throws Exception {
        if (absenceStateMap.isEmpty()) return;
        Set<String> live = new HashSet<>();
        for (EventRule r : snap.rules) if (isAbsence(r)) live.add(r.eventId);
        List<String> drop = new ArrayList<>();
        for (String k : absenceStateMap.keys()) if (!live.contains(k)) drop.add(k);
        for (String k : drop) clearAbsence(k, ctx);
    }

    /**
     * Fired processing-time timer, absence part (after the expiry sweep): each tracker of an enabled absence rule in
     * the current snapshot decides IGNORE / STALE / FIRE. FIRE opens and notifies an episode (completing car time
     * {@code lastTrueCarMs + absence_ms}); STALE counts {@code CriticalEventStaleMatches}. A tracker whose rule was
     * removed, disabled, changed version, or is now gated out by powertrain (D5) is dropped without a match.
     */
    private void absenceOnTimer(long timestamp, long now, String vehicleId, OnTimerContext ctx) throws Exception {
        if (absenceStateMap.isEmpty()) return;
        RuleSource.Snapshot snap = rules.current(now);
        onsetFingerprints = snap.onsetFingerprints;
        Map<String, EventRule> byId = new HashMap<>();
        for (EventRule r : snap.rules) if (isAbsence(r)) byId.put(r.eventId, r);
        List<String> keys = new ArrayList<>();
        for (String k : absenceStateMap.keys()) keys.add(k);
        for (String key : keys) {
            EventRule rule = byId.get(key);
            RuleState rs = ruleStateMap.get(key);
            if (rule == null || !rule.enabled || rs == null || rs.ruleVersion != rule.ruleVersion
                    || gatedOut(rule, vehicleId)) { // powertrain known and excluded since arming (review g6b c2 W1)
                clearAbsence(key, ctx);
                continue;
            }
            AbsenceTracker t = absenceStateMap.get(key);
            if (t == null) continue;
            EventRule.Form form = rule.forms.get(0);
            long completedCarMs = t.lastTrueCarMs + form.absenceMs; // read before onTimer disarms
            AbsenceTracker.Decision d = t.onTimer(timestamp, now, form.absenceMs, FRESHNESS_CUTOFF_MS);
            if (d == AbsenceTracker.Decision.IGNORE) continue;
            // The arming reading must have passed stage 1's bounds: one dated past now + tolerance can't notify.
            if (d == AbsenceTracker.Decision.FIRE && completedCarMs - now > FUTURE_TOLERANCE_MS) {
                d = AbsenceTracker.Decision.STALE;
            }
            absenceStateMap.put(key, t);
            if (d == AbsenceTracker.Decision.STALE) {
                staleMatchesCounter.inc();
                continue;
            }
            if (fireAbsence(vehicleId, rule, form, rs, completedCarMs, now, snap.catalog, ctx)) {
                // Store failure (review C2): no later reading will retry an absence, so the tracker stays armed
                // and a retry timer fires soon; freshness decides FIRE vs STALE then.
                t.retryAt(completedCarMs - form.absenceMs, now + ABSENCE_RETRY_INTERVAL_MS);
                absenceStateMap.put(key, t);
                ctx.timerService().registerProcessingTimeTimer(t.timerProcMs);
            }
        }
    }

    /**
     * Opens and notifies an absence episode through the condition path's store calls (one episode per car and event
     * while open; an open one means nothing to do). Evidence: the term's inputs' latest readings from state. The
     * known-place verdict is about {@code lastTrueCarMs} (the last reading's car time; review W3), not the
     * completing time, which is {@code absence_ms} past any location the car sent.
     *
     * @return true when the store threw (the caller retries), false otherwise
     */
    private boolean fireAbsence(String vehicleId, EventRule rule, EventRule.Form form, RuleState rs,
                             long completedCarMs, long now, SignalCatalog catalog, Context ctx) throws Exception {
        if (rs.hasOpenEpisode) return false;
        CarSignals cs = rs.formSignals.get(form.name);
        if (cs == null) return false;
        CriticalEventEvaluator.TermMatch tm = new CriticalEventEvaluator.TermMatch(0, form.terms.get(0).label);
        KnownPlaceLookup.Verdict knownPlace = null;
        if (rule.outsideKnownPlaces) {
            knownPlace = checkKnownPlace(vehicleId, completedCarMs - form.absenceMs);
            if (knownPlace == null || knownPlace.inside) return false; // fail closed, as the condition path
        }
        if (onsetSuppresses(rule, now, completedCarMs - form.absenceMs, true)) {
            return false; // latch onset already alerted (counted; recorded for a late-0 re-fire, T7.1c)
        }
        Episode ep = buildEpisode(vehicleId, rule, form, tm, cs, cs, true, now, completedCarMs, now, null,
                Collections.<RecordReader.Reading>emptyList(), catalog, knownPlace);
        try {
            EpisodeStore.OpenResult result = store.open(ep, now);
            if (result.outcome == EpisodeStore.OpenOutcome.OPENED) {
                setOpen(rs, ep.episodeKey, true, ep.expiresAtMs, ep.form, ep.openedAtCarMs, ep.ruleVersion);
                rs.clearHoldStartCarMs = -1L;
                rs.clearFormInUse = null;
                markOnsetAlerted(rule, ep.expiresAtMs, now);
                ctx.timerService().registerProcessingTimeTimer(ep.expiresAtMs + 1);
            } else if (result.existing != null) {
                EpisodeStore.Marker existing = result.existing;
                setOpen(rs, existing.episodeKey, existing.notified, existing.expiresAtMs, existing.form,
                        existing.openedAtCarMs, existing.ruleVersion);
                if (existing.notified) markOnsetAlertedExisting(rule, existing, now);
                ctx.timerService().registerProcessingTimeTimer(existing.expiresAtMs + 1);
            }
        } catch (EpisodeStoreException e) {
            writeFailuresCounter.inc();
            return true;
        }
        ruleStateMap.put(rule.eventId, rs);
        return false;
    }

    // ── once_per_onset_of (security g6 c1 W1) ──────────────────────────────────

    /**
     * The onset state key of a {@code once_per_onset_of} row: its literal {@code alert_group} (the validator refuses a
     * template) or, without one, its event id, plus the latch signal. Rows sharing the key share one
     * {@link OnsetTracker}, so {@code crash_stopped} and {@code crash_silent} alert once per crash between them.
     */
    static String onsetKey(EventRule rule) {
        String scope = rule.alertGroup != null ? "group:" + rule.alertGroup : "event:" + rule.eventId;
        return scope + "#" + rule.oncePerOnsetOf;
    }

    /**
     * Applies this record's latch readings of each onset key to its {@link OnsetTracker}, once per onset key. Every
     * row that declares the key feeds it, enabled or disabled, consistent or not (security g6 c3 W1 (a), c4 W1): a
     * tracker never goes blind while the key exists, so a latch reset while the rows are off or disagree still ends
     * the alerted onset, across any restart. Every reading of exactly 0 or 1 is applied, whatever the declaring rows'
     * {@code valid_min}/{@code valid_max} (security g6 c5 W1): the latch is {@code bool} (validator step 9), and rows
     * bounded away from 0 would otherwise hide the reset and leave a stale mark to suppress the next crash. Other
     * values are not applied. The rows' own evaluation still uses their bounds.
     * A reading dated past {@code now + }
     * {@link #FUTURE_TOLERANCE_MS} is skipped, as on the location path: it would set the tracker's last car time ahead
     * of every real reading, so the latch going 0 would be missed and the next real crash silenced (review b6 c1 W1).
     * A 0 older than the tracker's last reading still counts when dated after the current onset (review b6 c3 W1,
     * {@link OnsetTracker#onReading}): a reset whose 0s arrive after the next crash's 1s ends the alerted onset.
     * The tracker is written back once per record, only when a reading changed it (a newer reading always does, so
     * the state TTL, {@link #STATE_TTL_MS} OnCreateAndWrite, still runs from the latest reading).
     * With {@code zerosOnly} (a rate-limited record, security g6 c2 S1) only readings of 0 are applied.
     */
    private List<OnsetTracker.Refire> updateOnsets(RuleSource.Snapshot snap, JsonNode jn, SignalCatalog catalog,
                                                   long now, boolean zerosOnly) throws Exception {
        List<OnsetTracker.Refire> refires = Collections.emptyList();
        Map<String, Integer> signalByKey = null;
        for (EventRule rule : snap.rules) {
            if (rule.oncePerOnsetOf == -1) continue; // disabled rows too (security g6 c4 W1)
            if (signalByKey == null) signalByKey = new LinkedHashMap<>();
            signalByKey.put(onsetKey(rule), rule.oncePerOnsetOf);
        }
        if (signalByKey == null) return refires;
        for (Map.Entry<String, Integer> e : signalByKey.entrySet()) {
            int signal = e.getValue();
            OnsetTracker t = null;
            boolean changed = false;
            for (RecordReader.Reading r : RecordReader.read(jn, catalog, Set.of(signal))) {
                if (r.signalId != signal || r.carTimeMs - now > FUTURE_TOLERANCE_MS) continue;
                if (r.value != 0.0 && (zerosOnly || r.value != 1.0)) continue; // exactly 0 or 1 (c5 W1)
                if (t == null) t = onsetStateMap.get(e.getKey());
                if (t == null) t = new OnsetTracker();
                long onsetBefore = t.onsetCarMs;
                if (t.onReading(r.value, r.carTimeMs)) {
                    changed = true;
                    // T7.1c: a late 0 moved the onset off the alerted one; the old onset's suppressed matches dated
                    // after that 0 are the new onset's and re-run (reEvaluateSuppressed).
                    List<OnsetTracker.Refire> taken = t.takeRefires(onsetBefore);
                    if (!taken.isEmpty()) {
                        if (refires.isEmpty()) refires = new ArrayList<>();
                        refires.addAll(taken);
                    }
                }
            }
            if (changed) onsetStateMap.put(e.getKey(), t);
        }
        return refires;
    }

    /**
     * Deletes this car's trackers of onset keys that no row of {@code snap} declares (security g6 c4 W1). Such a
     * tracker sees no reading, so when the key is declared again it may hold a mark whose onset the car has since
     * reset; deleting it fails toward alerting. A car silent through the gap missed no readings, so keeping its
     * tracker until its next record is safe. Costs one {@code MapState.isEmpty()} on every record, stubs included (an
     * iterator seek on RocksDB), plus a key iteration only when the car has trackers (security g6 c5).
     */
    private void dropOrphanOnsets(RuleSource.Snapshot snap) throws Exception {
        if (onsetStateMap.isEmpty()) return;
        List<String> orphans = null;
        for (String key : onsetStateMap.keys()) {
            if (snap.onsetKeys.contains(key)) continue;
            if (orphans == null) orphans = new ArrayList<>();
            orphans.add(key);
        }
        if (orphans != null) for (String key : orphans) onsetStateMap.remove(key);
    }

    /**
     * True (and counted) when the row's latch onset was already alerted, that alert's window has passed, and the mark
     * was made under the key's current fingerprint ({@link OnsetTracker#markValid}). Off for a key whose rows
     * disagree. A tracker that would suppress under a mark of another configuration is restarted and written back,
     * and doesn't suppress (security g6 c3 W1 (b)).
     */
    private boolean onsetSuppresses(EventRule rule, long now) throws Exception {
        return onsetSuppresses(rule, now, -1L, false);
    }

    /**
     * {@link #onsetSuppresses(EventRule, long)}, and when suppressed with {@code matchCarMs >= 0} also records the
     * match ({@link OnsetTracker#noteSuppressedMatch}: the matching reading's car time and its in-order verdict),
     * so a late 0 that moves the onset re-runs it ({@link #reEvaluateSuppressed}, T7.1c).
     */
    private boolean onsetSuppresses(EventRule rule, long now, long matchCarMs, boolean inOrder) throws Exception {
        if (rule.oncePerOnsetOf == -1) return false;
        String key = onsetKey(rule);
        String fp = onsetFingerprints.get(key);
        if (fp == null) return false; // suppression off (rows disagree) or no enabled row has the key
        OnsetTracker t = onsetStateMap.get(key);
        if (t == null || !t.suppresses(now)) return false;
        if (!t.markValid(fp)) {
            t.restartOnset();
            onsetStateMap.put(key, t);
            return false;
        }
        boolean changed = false;
        if (t.noteSuppressed(rule.eventId)) { // once per (onset, row), not per record (review b6 c1 S4)
            onsetSuppressedCounter.inc();
            changed = true;
        }
        if (matchCarMs >= 0 && t.noteSuppressedMatch(rule.eventId, matchCarMs, inOrder)) changed = true;
        if (changed) onsetStateMap.put(key, t);
        return true;
    }

    /**
     * A notified episode of the row opened (or was promoted): its latch onset is alerted under the key's current
     * fingerprint at {@code now} (write back). Nothing for a key whose suppression is off.
     */
    private void markOnsetAlerted(EventRule rule, long expiresAtMs, long now) throws Exception {
        if (rule.oncePerOnsetOf == -1) return;
        String key = onsetKey(rule);
        String fp = onsetFingerprints.get(key);
        if (fp == null) return;
        OnsetTracker t = onsetStateMap.get(key);
        if (t == null) return;
        if (t.markAlerted(expiresAtMs, fp)) onsetStateMap.put(key, t);
    }

    /**
     * The store returned an existing notified marker: mark the current onset alerted only when the marker was opened
     * at or after it (security g6 c2 S2), so a marker of an earlier onset (a race after state loss) can't suppress
     * the current one.
     */
    private void markOnsetAlertedExisting(EventRule rule, EpisodeStore.Marker existing, long now) throws Exception {
        if (rule.oncePerOnsetOf == -1) return;
        OnsetTracker t = onsetStateMap.get(onsetKey(rule));
        if (t == null || existing.openedAtCarMs < t.onsetCarMs) return;
        markOnsetAlerted(rule, existing.expiresAtMs, now);
    }

    /**
     * T7.1c (decision 157): a late 0 moved a group's onset off the alerted one, and the old onset had suppressed
     * matches dated after that 0 ({@link OnsetTracker#takeRefires}): they were the new onset's, so each re-runs now
     * through the normal path, which decides suppression, the store open and the onset mark as usual (so a re-run
     * notifies at most once per row and onset). Condition rows (not hold) evaluate the selected form on the car's
     * current windows and open only if it still matches, with the recorded completing car time and in-order verdict;
     * freshness is judged now (review t71cd c1 W1), as on every other path, so a re-run past
     * {@link #FRESHNESS_CUTOFF_MS} opens unnotified and counts stale. Absence rows fire at the recorded arming
     * reading ({@code + absence_ms}) after {@link AbsenceTracker#onTimer}'s STALE check, judged now (a stale one is
     * counted and opens nothing, as on the timer path); a store failure re-arms a retry as the timer path does.
     * Condition rows run first.
     * Skipped: a row no longer enabled, of another version, gated out by powertrain, with an episode already open, or
     * a hold row (decisions log residue).
     */
    private void reEvaluateSuppressed(List<OnsetTracker.Refire> refires, String vehicleId,
                                      RuleSource.Snapshot snap, long now, Context ctx) throws Exception {
        if (refires.isEmpty()) return;
        Map<String, OnsetTracker.Refire> byId = new HashMap<>();
        for (OnsetTracker.Refire r : refires) byId.put(r.eventId, r);
        for (int pass = 0; pass < 2; pass++) {
            for (EventRule rule : snap.rules) {
                OnsetTracker.Refire r = byId.get(rule.eventId);
                if (r == null || isAbsence(rule) != (pass == 1)) continue;
                if (!rule.enabled || isHold(rule) || gatedOut(rule, vehicleId)) continue;
                RuleState rs = ruleStateMap.get(rule.eventId);
                if (rs == null || rs.ruleVersion != rule.ruleVersion || rs.hasOpenEpisode) continue;
                if (pass == 0) {
                    if (rs.selectedForm == null) continue;
                    EventRule.Form form = formByName(rule.forms, rs.selectedForm);
                    CarSignals cs = form == null ? null : rs.formSignals.get(form.name);
                    if (cs == null) continue;
                    CriticalEventEvaluator.TermMatch tm = CriticalEventEvaluator.firstMatch(form, cs);
                    if (tm == null) continue; // no longer matches on the current windows
                    openOnMatch(vehicleId, rule, rs, form, tm, cs, r.matchCarMs, r.inOrder, now, ctx,
                            Collections.<RecordReader.Reading>emptyList(), snap.catalog, Episode.TRIGGER_CLOUD,
                            null);
                    ruleStateMap.put(rule.eventId, rs);
                } else {
                    EventRule.Form form = rule.forms.get(0);
                    long completedCarMs = r.matchCarMs + form.absenceMs;
                    // AbsenceTracker.onTimer's STALE check and the timer path's future bound, judged now (W1)
                    if (now - completedCarMs > FRESHNESS_CUTOFF_MS || completedCarMs - now > FUTURE_TOLERANCE_MS) {
                        staleMatchesCounter.inc();
                        continue;
                    }
                    if (fireAbsence(vehicleId, rule, form, rs, completedCarMs, now, snap.catalog, ctx)) {
                        AbsenceTracker t = absenceStateMap.get(rule.eventId);
                        if (t == null) t = new AbsenceTracker();
                        t.retryAt(r.matchCarMs, now + ABSENCE_RETRY_INTERVAL_MS);
                        absenceStateMap.put(rule.eventId, t);
                        ctx.timerService().registerProcessingTimeTimer(t.timerProcMs);
                    }
                }
            }
        }
    }

    /** A CLEARED episode of the row: the group's latch starts over. */
    private void resetOnset(EventRule rule) throws Exception {
        if (rule.oncePerOnsetOf == -1) return;
        String key = onsetKey(rule);
        OnsetTracker t = onsetStateMap.get(key);
        if (t == null) return;
        t.reset();
        onsetStateMap.put(key, t);
    }

    private static String holdKey(String eventId, String formName, int termIndex) {
        return eventId + "#" + formName + "#" + termIndex;
    }

    /** Drops this rule's hold progress for every form. */
    private void clearHolds(String eventId) throws Exception {
        removeHolds(eventId + "#", null);
    }

    /** Drops this rule's hold progress of every form but {@code formName} (a form not evaluated can't keep holding). */
    private void resetHoldsExcept(String eventId, String formName) throws Exception {
        removeHolds(eventId + "#", eventId + "#" + formName + "#");
    }

    private void removeHolds(String rulePrefix, String keepPrefix) throws Exception {
        List<String> drop = new ArrayList<>();
        for (String k : holdStateMap.keys()) {
            if (k.startsWith(rulePrefix) && (keepPrefix == null || !k.startsWith(keepPrefix))) drop.add(k);
        }
        for (String k : drop) holdStateMap.remove(k);
    }

    /**
     * Feeds this evaluation to every term's {@link HoldTracker} of {@code form} (all terms, not first match) at the
     * record's car time; returns the first term whose hold completed on it, or null.
     */
    private CriticalEventEvaluator.TermMatch holdMatch(String eventId, EventRule.Form form, CarSignals cs,
                                                        long recordCarTime) throws Exception {
        long maxGapMs = 0L;
        for (EventRule.Input inp : form.inputs) maxGapMs = Math.max(maxGapMs, inp.maxIntervalMs);
        CriticalEventEvaluator.TermMatch match = null;
        for (int i = 0; i < form.terms.size(); i++) {
            EventRule.Term term = form.terms.get(i);
            CriticalEventEvaluator.Truth truth = CriticalEventEvaluator.evaluate(term.ast, cs);
            String key = holdKey(eventId, form.name, i);
            HoldTracker tracker = holdStateMap.get(key);
            if (tracker == null) tracker = new HoldTracker();
            boolean complete = tracker.update(truth, recordCarTime, form.holdMs, maxGapMs);
            holdStateMap.put(key, tracker); // write back: RocksDB returns a copy
            if (complete && match == null) {
                match = new CriticalEventEvaluator.TermMatch(i, term.label, tracker.holdStartCarMs);
            }
        }
        return match;
    }

    /**
     * Known-place verdict for the car's latest location; null (and counted as unchecked) when there is no location,
     * the location is more than {@link #FRESHNESS_CUTOFF_MS} older than the completing reading's car time
     * {@code completingCarTimeMs}, or there is no lookup. Inside → counted as suppressed.
     */
    private KnownPlaceLookup.Verdict checkKnownPlace(String vehicleId, long completingCarTimeMs) throws Exception {
        double[] loc = latestLocationState.value();
        if (loc == null || knownPlaces == null || completingCarTimeMs - (long) loc[2] > FRESHNESS_CUTOFF_MS) {
            knownPlaceUncheckedCounter.inc();
            return null;
        }
        KnownPlaceLookup.Verdict v;
        try {
            v = knownPlaces.check(vehicleId, loc[0], loc[1]);
        } catch (Exception e) {
            knownPlaceUncheckedCounter.inc();
            return null;
        }
        if (v == null) {
            knownPlaceUncheckedCounter.inc();
            return null;
        }
        if (v.inside) knownPlaceSuppressedCounter.inc();
        return v;
    }

    /**
     * The record's location {lat, lon}: top-level {@code lat}/{@code lng} (simulator, FW), {@code latitude}/
     * {@code longitude}, or {@code location.latitude}/{@code location.longitude} (FWE); null when absent or out of
     * range.
     */
    static double[] readLocation(JsonNode record) {
        double[] p = latLon(record.get("lat"), record.get("lng"));
        if (p == null) p = latLon(record.get("latitude"), record.get("longitude"));
        if (p == null) {
            JsonNode l = record.get("location");
            if (l != null && l.isObject()) p = latLon(l.get("latitude"), l.get("longitude"));
        }
        return p;
    }

    private static double[] latLon(JsonNode lat, JsonNode lon) {
        Double a = number(lat);
        Double b = number(lon);
        if (a == null || b == null) return null;
        if (Math.abs(a) > 90.0 || Math.abs(b) > 180.0) return null;
        return new double[]{a, b};
    }

    private static Double number(JsonNode n) {
        if (n == null || n.isNull() || n.isBoolean()) return null;
        double v;
        if (n.isNumber()) v = n.asDouble();
        else if (n.isTextual()) {
            try { v = Double.parseDouble(n.asText().trim()); } catch (NumberFormatException e) { return null; }
        } else return null;
        return Double.isFinite(v) ? v : null;
    }

    /** {@code alert_group} with {@code {label}} replaced by the matched term's label; null when the row has none. */
    static String resolveAlertGroup(String template, String label) {
        if (template == null) return null;
        return template.replace("{label}", label != null ? label : "");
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

    // ── Match path and car triggers (stage 2b D6, S14) ───────────────────────

    /**
     * Stage 1's open path for a TRUE term of {@code form} on {@code cs}, shared by the cloud match and the car-trigger
     * re-check: the {@code outside_known_places} check (fail closed), the onset check, then
     * {@link EpisodeStore#open} with {@code notified = fresh(completingCarTime) && inOrder}; OPENED or ALREADY_OPEN
     * sets the episode cache, the onset tracker and the sweep timer. {@code trigger} and {@code attributes} go on the
     * episode ({@link #buildEpisode}).
     */
    private void openOnMatch(String vehicleId, EventRule rule, RuleState rs, EventRule.Form form,
                             CriticalEventEvaluator.TermMatch tm, CarSignals cs, long completingCarTime,
                             boolean inOrder, long now, Context ctx, List<RecordReader.Reading> readings,
                             SignalCatalog catalog, String trigger, Map<String, Object> attributes)
            throws Exception {
        KnownPlaceLookup.Verdict knownPlace = null;
        if (rule.outsideKnownPlaces) {
            knownPlace = checkKnownPlace(vehicleId, completingCarTime);
            if (knownPlace == null || knownPlace.inside) return;
        }
        boolean fresh = isFresh(now, completingCarTime);
        // latch onset already alerted (the match is recorded for a late-0 re-run, T7.1c)
        if (onsetSuppresses(rule, now, completingCarTime, inOrder)) return;
        if (!fresh) staleMatchesCounter.inc();
        boolean notify = fresh && inOrder;
        Episode ep = buildEpisode(vehicleId, rule, form, tm, cs, cs,
                notify, now, completingCarTime, now, ctx.timestamp(), readings, catalog,
                knownPlace, trigger, attributes);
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
                if (notify) markOnsetAlerted(rule, ep.expiresAtMs, now);
                clearHolds(rule.eventId); // the next episode needs a fresh hold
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
                    if (existing.notified) markOnsetAlertedExisting(rule, existing, now);
                    ctx.timerService().registerProcessingTimeTimer(existing.expiresAtMs + 1);
                }
            }
        } catch (EpisodeStoreException e) {
            writeFailuresCounter.inc();
        }
    }

    /** Geofencing T7.2: the record's {@code campaignSyncId} names {@link #MOVED_CAR_CAMPAIGN}. */
    static boolean isMovedCarTrigger(JsonNode jn) {
        JsonNode c = jn.get("campaignSyncId");
        return c != null && c.isTextual() && MOVED_CAR_CAMPAIGN.equals(com.cms.telemetry.SyncIds.baseName(c.asText()));
    }

    /**
     * Geofencing T7.2 (spec D7, car trigger): the moved evaluator's readings from a {@code cms-critical-vehicle_moved}
     * upload, or null when it gives none. Fail closed, each counted, nothing read further:
     * <ul>
     *   <li>the {@code vehicle_moved} catalog row is disabled, absent, or has no {@code car_form}:
     *       {@code CarTriggerUnknownCampaign} (the record's own reading still reaches the evaluator, as any record's);
     *   <li>its {@code postTriggerCollectionDuration} is outside [{@link VehicleMovedEvaluator#CAR_TRIGGER_MIN_POST_MS},
     *       {@link VehicleMovedEvaluator#CAR_TRIGGER_MAX_POST_MS}] (no sample bound), or there is no signal catalog:
     *       {@code CarTriggerRefused};
     *   <li>no valid ignition sample, or the newest valid input sample is more than {@link #FRESHNESS_CUTOFF_MS}
     *       old: {@code CarTriggerStale}.
     * </ul>
     * Samples ({@link RecordReader#readSamples}: future, NaN/infinite and same-time duplicates already dropped and
     * counted {@code CarTriggerSamplesDropped}) of ignition (60) and speed (66): at most
     * {@link VehicleMovedEvaluator#carTriggerSampleBound} per input, newest kept (the rest counted dropped); an
     * ignition sample other than 0 or 1, or a speed outside 0-400 km/h, is invalid (counted
     * {@code InvalidReadings} once per signal) and skipped. One reading per car time that has a kept sample, in
     * car-time order, carrying the newest ignition and speed at or before it (samples of both inputs at one car time
     * make one reading; readings start at the first ignition sample) and no location (the upload has none, so only
     * the speed half of the rule can open from it; S13).
     */
    private List<MovedReading> movedTriggerReadings(JsonNode jn, String vehicleId, SignalCatalog catalog, long now) {
        FenceCatalog.Row row = fenceSource.catalog().row(VehicleMovedEvaluator.EVENT_ID);
        if (row == null || !row.enabled || !row.hasCarForm) {
            carTriggerUnknownCampaignCounter.inc();
            return null;
        }
        int bound = VehicleMovedEvaluator.carTriggerSampleBound(row.carPostTriggerMs);
        if (bound < 0 || catalog == null) { // no bound, or no signal catalog to read the samples with
            carTriggerRefusedCounter.inc();
            return null;
        }
        RecordReader.Samples read = RecordReader.readSamples(jn, catalog, List.of(IGNITION_SIGNAL, SPEED_SIGNAL), now,
                FUTURE_TOLERANCE_MS);
        String unit = catalog.unitOf(SPEED_SIGNAL);
        long dropped = (long) read.nonFinite + read.future + read.duplicates;
        List<RecordReader.Reading> kept = new ArrayList<>();
        long newestValid = Long.MIN_VALUE;
        boolean ignitionSeen = false;
        for (Map.Entry<Integer, List<RecordReader.Reading>> e : read.bySignal.entrySet()) {
            List<RecordReader.Reading> list = e.getValue();
            if (list.size() > bound) { // S14: newest kept
                dropped += list.size() - bound;
                list = list.subList(list.size() - bound, list.size());
            }
            boolean invalidCounted = false;
            for (RecordReader.Reading r : list) {
                boolean valid = r.signalId == IGNITION_SIGNAL
                        ? (r.value == 0.0 || r.value == 1.0)
                        : VehicleMovedEvaluator.validTriggerSpeed(r.value, unit);
                if (!valid) {
                    if (!invalidCounted) { invalidReadingsCounter.inc(); invalidCounted = true; }
                    continue;
                }
                if (r.signalId == IGNITION_SIGNAL) ignitionSeen = true;
                newestValid = Math.max(newestValid, r.carTimeMs);
                kept.add(r);
            }
        }
        if (dropped > 0) carTriggerSamplesDroppedCounter.inc(dropped);
        if (!ignitionSeen || now - newestValid > FRESHNESS_CUTOFF_MS) {
            carTriggerStaleCounter.inc();
            return null;
        }
        kept.sort(Comparator.comparingLong(r -> r.carTimeMs)); // stable: ties keep ignition before speed
        List<MovedReading> out = new ArrayList<>(kept.size());
        Double ign = null;
        Double spd = null;
        for (int i = 0; i < kept.size(); i++) {
            RecordReader.Reading r = kept.get(i);
            if (r.signalId == IGNITION_SIGNAL) ign = r.value;
            else spd = r.value;
            boolean lastAtThisTime = i + 1 == kept.size() || kept.get(i + 1).carTimeMs != r.carTimeMs;
            if (ign == null || !lastAtThisTime) continue;
            out.add(new MovedReading(vehicleId, r.carTimeMs, ign != 0.0, spd, unit, null, null));
        }
        return out;
    }

    /** {@code cms-critical-<event>} for {@code critical_event.<event>} ({@code compile_critical_campaigns.event_name}). */
    static String carCampaignName(String eventId) {
        String shortId = eventId.startsWith(EVENT_ID_PREFIX) ? eventId.substring(EVENT_ID_PREFIX.length()) : eventId;
        return CAR_CAMPAIGN_PREFIX + shortId;
    }

    /**
     * The car trigger a record carries (D6): its {@code campaignSyncId}'s base name ({@link
     * com.cms.telemetry.SyncIds#baseName}) equals {@link #carCampaignName} of an enabled row with {@code car_form} in
     * {@code snap}. A {@code cms-critical-*} name matching no such row counts {@code CarTriggerUnknownCampaign} and
     * gets no re-check; any other campaign (or none) is not a car trigger. The event is never parsed out of the name.
     */
    private EventRule carTriggerRule(JsonNode jn, RuleSource.Snapshot snap) {
        JsonNode c = jn.get("campaignSyncId");
        if (c == null || !c.isTextual()) return null;
        String name = com.cms.telemetry.SyncIds.baseName(c.asText());
        if (!name.startsWith(CAR_CAMPAIGN_PREFIX)) return null;
        // Geofencing T7.2: cms-critical-vehicle_moved is the moved evaluator's trigger (evaluateGeofencing), never a
        // condition row's; that path counts it known or unknown, once per record.
        if (MOVED_CAR_CAMPAIGN.equals(name)) return null;
        for (EventRule rule : snap.rules) {
            if (rule.enabled && hasCarForm(rule) && carCampaignName(rule.eventId).equals(name)) return rule;
        }
        carTriggerUnknownCampaignCounter.inc();
        return null;
    }

    private static boolean hasCarForm(EventRule rule) {
        return rule.carForm != null && rule.carForm.isObject();
    }

    private static final java.util.regex.Pattern CAR_WINDOW = java.util.regex.Pattern.compile(
            "(prev_)?last_window_(?:min|max|avg)\\(\\s*signal\\(\\s*\\d+\\s*\\)\\s*,\\s*(\\d+)\\s*\\)");

    /**
     * S14 bound per input signal of a car trigger: the row's {@code car_form.maxSampleCount[<id>]} when it carries
     * one (an integer >= 1), else the compiler's sizing ({@code compile_critical_campaigns} module docstring):
     * {@code ceil(history_ms / rate_ms) + 1}, {@code history_ms} = the cloud terms' longest window span (2W
     * {@code last_window_*}, 3W {@code prev_last_window_*}; clear excluded) plus the car condition's (W, 2W), and
     * {@code rate_ms} = {@code car_form.sample_interval_ms[<id>]}, else {@link #CAR_TRIGGER_FLOOR_INTERVAL_MS}. The
     * compiler's rate is never shorter (it takes the catalog cycle and the DBC frame cycle), so this bound is at or
     * above the compiled {@code maxSampleCount}: a real upload is never cut, a forged burst is bounded.
     * @return null when the row gives no bound (no textual {@code car_form.condition}, or a count or interval that
     *         isn't a positive integer, or a {@code postTriggerCollectionDuration} outside [0, the longest cloud
     *         window]): the trigger is refused
     */
    static Map<Integer, Integer> carTriggerSampleBounds(EventRule rule) {
        long historyMs = carTriggerHistoryMs(rule);
        if (historyMs < 0) return null;
        JsonNode car = rule.carForm;
        // T7.1d: compile_critical_campaigns.buffer_ms: the buffer also holds the samples FWE keeps for
        // postTriggerCollectionDuration after the trigger (it uploads at trigger + P).
        // P is refused, as the compiler refuses a P0 row's, unless an integer in [0, the row's longest cloud window]
        // (review t71cd c1 S3): a value past the long range or that bound would truncate or overflow the sizing below.
        JsonNode post = car.get("postTriggerCollectionDuration");
        if (post != null) {
            if (!post.isIntegralNumber() || !post.canConvertToLong()) return null;
            long p = post.asLong();
            if (p < 0 || p > carTriggerLongestCloudWindowMs(rule)) return null;
            historyMs += p;
        }
        JsonNode counts = car.get("maxSampleCount");
        JsonNode intervals = car.get("sample_interval_ms");
        Map<Integer, Integer> out = new HashMap<>();
        for (EventRule.Form f : rule.forms) {
            for (EventRule.Input inp : f.inputs) {
                if (out.containsKey(inp.signalId)) continue;
                String key = Integer.toString(inp.signalId);
                JsonNode n = counts == null ? null : counts.get(key);
                if (n != null) {
                    if (!n.isIntegralNumber() || n.asLong() < 1 || n.asLong() > Integer.MAX_VALUE) return null;
                    out.put(inp.signalId, n.asInt());
                    continue;
                }
                long rate = CAR_TRIGGER_FLOOR_INTERVAL_MS;
                JsonNode iv = intervals == null ? null : intervals.get(key);
                if (iv != null) {
                    if (!iv.isIntegralNumber() || iv.asLong() < 1) return null;
                    rate = iv.asLong();
                }
                out.put(inp.signalId, (int) Math.min(Integer.MAX_VALUE, (historyMs + rate - 1) / rate + 1));
            }
        }
        return out;
    }

    /**
     * {@code compile_critical_campaigns.row_history_ms}: the cloud terms' longest window span (2W
     * {@code last_window_*}, 3W {@code prev_last_window_*}; clear excluded) plus the car condition's (W, 2W).
     * @return -1 when the row has no textual {@code car_form.condition}
     */
    static long carTriggerHistoryMs(EventRule rule) {
        JsonNode cond = rule.carForm == null ? null : rule.carForm.get("condition");
        if (cond == null || !cond.isTextual()) return -1L;
        long cloudMs = 0;
        for (EventRule.Form f : rule.forms) {
            for (EventRule.Term t : f.terms) {
                if (t.ast != null && !t.ast.isError()) cloudMs = Math.max(cloudMs, windowSpan(t.ast.tree(), 2, 3));
            }
        }
        long carMs = 0;
        java.util.regex.Matcher m = CAR_WINDOW.matcher(cond.asText());
        while (m.find()) carMs = Math.max(carMs, Long.parseLong(m.group(2)) * (m.group(1) != null ? 2 : 1));
        return cloudMs + carMs;
    }

    /**
     * {@code compile_critical_campaigns.longest_cloud_window_ms}: the longest window W of the row's cloud terms
     * ({@code prev_} counts W too; clear excluded), 0 with none. The bound on {@code postTriggerCollectionDuration}.
     */
    static long carTriggerLongestCloudWindowMs(EventRule rule) {
        long w = 0;
        for (EventRule.Form f : rule.forms) {
            for (EventRule.Term t : f.terms) {
                if (t.ast != null && !t.ast.isError()) w = Math.max(w, windowSpan(t.ast.tree(), 1, 1));
            }
        }
        return w;
    }

    /**
     * Per-car, per-event throttle of the unconfirmed-trigger history write (S14, security t71 c1 W1), in processing
     * time: {@code max(1000, history_ms)}, the history term capped at {@link #FRESHNESS_CUTOFF_MS} -
     * {@link #CAR_TRIGGER_P0_UPLOAD_MARGIN_MS} for a P0 row. A write throttle only: it never skips a re-check. It was
     * the compiler's interval floor until prompt 460; a P0 car campaign now fires at 1000-2000 ms
     * ({@code compile_critical_campaigns.P0_MAX_TRIGGER_INTERVAL_MS}, FWE's hold after a campaign load), so for P0
     * rows this throttle is longer than the car's interval and extra unconfirmed triggers inside it go into the next
     * write's count. -1 with no history.
     */
    static long carTriggerMinIntervalMs(EventRule rule) {
        long hist = carTriggerHistoryMs(rule);
        if (hist < 0) return -1L;
        if ("P0".equals(rule.severityHint)) hist = Math.min(hist, FRESHNESS_CUTOFF_MS - CAR_TRIGGER_P0_UPLOAD_MARGIN_MS);
        return Math.max(CAR_TRIGGER_MIN_INTERVAL_MS, hist);
    }

    /** Longest window span in a condition tree: {@code period * lastFactor} or {@code * prevFactor} for PREV_. */
    @SuppressWarnings("unchecked")
    private static long windowSpan(Object node, long lastFactor, long prevFactor) {
        long longest = 0;
        if (node instanceof List) {
            for (Object item : (List<?>) node) longest = Math.max(longest, windowSpan(item, lastFactor, prevFactor));
            return longest;
        }
        if (!(node instanceof Map)) return 0;
        Map<String, Object> m = (Map<String, Object>) node;
        if (m.containsKey("window")) {
            long period = ((Number) m.get("periodMs")).longValue();
            return period * (String.valueOf(m.get("window")).startsWith("PREV_") ? prevFactor : lastFactor);
        }
        for (Object v : m.values()) longest = Math.max(longest, windowSpan(v, lastFactor, prevFactor));
        return longest;
    }

    /**
     * Runnable rule on the re-check's scratch state (T7.1, c3 S1). Stage 1's rule with one change: an input the
     * form's terms read only through {@code signal(x)} (no window function) needs 1 reading, not
     * {@link #RUNNABLE_MIN_READINGS}; an input a term reads through a window still needs
     * {@link #RUNNABLE_MIN_READINGS}. The silence half is taken against the newest applied sample, and the median
     * interval half once the input has 2 readings. Why: an upload carries what the car condition needed, so
     * {@code crash_stopped}'s instantaneous form uploads 1 sample per input ({@code maxSampleCount} 1), and stage 1's
     * 3-reading minimum would make every crash trigger unconfirmable.
     */
    static boolean scratchRunnable(EventRule.Form form, CarSignals cs, long newestCarMs) {
        List<long[]> windowed = new ArrayList<>();
        for (EventRule.Term t : form.terms) collectWindowSignals(t.ast, windowed);
        Set<Integer> windowedIds = new HashSet<>();
        for (long[] w : windowed) windowedIds.add((int) w[0]);
        for (EventRule.Input inp : form.inputs) {
            int count = cs.readingCount(inp.signalId);
            if (count < (windowedIds.contains(inp.signalId) ? RUNNABLE_MIN_READINGS : 1)) return false;
            long lastSeen = cs.lastSeenCarMs(inp.signalId);
            if (lastSeen < 0) return false;
            if (newestCarMs - lastSeen > (long) RUNNABLE_SILENCE_FACTOR * inp.maxIntervalMs) return false;
            if (count >= 2 && cs.medianIntervalMs(inp.signalId) > inp.maxIntervalMs) return false;
        }
        return true;
    }

    /**
     * Re-check of a car trigger (D6, S14; T7.1 re-check model, decision 152). The record's {@code samples} for the
     * rule's inputs ({@link RecordReader#readSamples}: every {@code fieldsFor} key merged, NaN/infinite, future and
     * same-time duplicate samples dropped), at most {@link #carTriggerSampleBounds} per input (oldest dropped first),
     * readings outside an input's valid range ignored (counted as {@link #invalidReadings}). Dropped samples count
     * {@code CarTriggerSamplesDropped}.
     *
     * <p>The samples go, in car-time order, into <b>scratch</b> {@link CarSignals} (one per form, seeded only from the
     * upload), never into the car's live windows: the 15 s feed would make older upload samples
     * {@code LATE_IGNORED} there. After <b>each</b> applied sample that closed a window or updated a latest value,
     * the first form that is {@link #scratchRunnable} is evaluated (this record's event only). The first TRUE term
     * goes through stage 1's match path: with no open episode {@link #openOnMatch} (freshness on the completing
     * sample, onset and known-place checks, {@code trigger: car}, attributes {@code campaignSyncId} and
     * {@code carTriggerSampleCount} = samples applied up to the match); with an open not-notified episode a fresh
     * match promotes it. The record's in-order check does not apply (review t71 c1 W1, {@link #confirmCarTrigger}); a notified episode is left alone (one marker per
     * {@code (vehicleId, event_id)} across car and cloud). No TRUE evaluation: {@link #recordUnconfirmedTrigger}.
     * In the rule loop this runs before step 8's open/promote for the trigger's own rule (T7.5b), so a match on the
     * upload's samples opens the episode with {@code trigger: car} and its campaign attributes; the record's scalars
     * have already gone into the car's live windows (step 5, as for any record) and step 8 then runs as for any
     * record: it meets the episode the re-check opened, or, if the re-check didn't confirm, may open or promote
     * from the live windows.
     *
     * <p>Gate ({@link #carTriggerSamplesIfFresh}, security t71 c1 W1 and c2 S1, t75 S2, applied by the caller): a
     * trigger whose newest kept valid input sample is more than {@link #FRESHNESS_CUTOFF_MS} old, or that keeps no
     * valid input sample, counts {@code CarTriggerStale} and is refused before anything else (no re-check, no write,
     * no state change): a stale match could never notify. An unconfirmed trigger's history item carries that
     * sample's car time ({@link CarTriggerGate#newestValidCarMs}, security t75 S1), never the record's
     * {@code vehicleTime}, so the stored time is bounded by the gate.
     * Every other trigger is re-checked; no
     * limit skips a re-check (c1 W2: a limit would let one forged trigger hold back a real one). Only the
     * unconfirmed history write is throttled ({@link #recordUnconfirmedTrigger}). Stage 1's 1 s S5 limit never drops
     * a car trigger ({@link #carTriggerOnly}); the record's scalars keep S5. Overlapping uploads: a sample at or
     * before the newest car time an earlier <b>confirmed</b> trigger of the same car and event applied (one whose
     * match opened or promoted an episode, or met the already-notified one; c1 W2: an unconfirmed or forged trigger
     * never arms it) still seeds the scratch windows, but is not evaluated after and not counted in the sample
     * count. A {@code hold}/{@code absence} row (the compiler refuses
     * {@code car_form} on both) or a row with no bound counts {@code CarTriggerRefused}, no re-check.
     */
    private void recheckCarTrigger(String vehicleId, EventRule rule, RuleState rs, JsonNode jn,
                                   long now, Context ctx, SignalCatalog catalog,
                                   CarTriggerGate gate, Set<Integer> invalidSignalIdsThisRecord)
            throws Exception {
        RecordReader.Samples read = gate.read;
        String campaign = com.cms.telemetry.SyncIds.baseName(jn.get("campaignSyncId").asText());
        Map<Integer, Integer> bounds = isHold(rule) || isAbsence(rule) ? null : carTriggerSampleBounds(rule);
        if (bounds == null) {
            carTriggerRefusedCounter.inc();
            return;
        }
        Long appliedBefore = carTriggerAppliedMap.get(rule.eventId);
        long overlapUpTo = appliedBefore == null ? Long.MIN_VALUE : appliedBefore;
        Map<Integer, EventRule.Input> inputBySignal = carTriggerInputs(rule);
        long dropped = (long) read.nonFinite + read.future + read.duplicates;
        List<RecordReader.Reading> samples = new ArrayList<>();
        for (Map.Entry<Integer, List<RecordReader.Reading>> e : read.bySignal.entrySet()) {
            List<RecordReader.Reading> list = e.getValue();
            int bound = bounds.get(e.getKey());
            if (list.size() > bound) { // S14: newest kept
                dropped += list.size() - bound;
                list = list.subList(list.size() - bound, list.size());
            }
            EventRule.Input inp = inputBySignal.get(e.getKey());
            for (RecordReader.Reading r : list) {
                if (!inp.isValid(r.value)) {
                    if (invalidSignalIdsThisRecord.add(r.signalId)) invalidReadingsCounter.inc();
                    continue;
                }
                samples.add(r);
            }
        }
        if (dropped > 0) carTriggerSamplesDroppedCounter.inc(dropped);
        samples.sort(Comparator.comparingLong(r -> r.carTimeMs)); // stable: ties keep signal order

        Map<String, CarSignals> scratch = new LinkedHashMap<>();
        for (EventRule.Form form : rule.forms) {
            CarSignals cs = new CarSignals();
            CriticalEventEvaluator.trackForm(form, cs);
            scratch.put(form.name, cs);
        }
        int applied = 0;
        long newestApplied = overlapUpTo;
        for (RecordReader.Reading r : samples) {
            boolean overlap = r.carTimeMs <= overlapUpTo;
            if (!overlap) {
                applied++;
                newestApplied = Math.max(newestApplied, r.carTimeMs);
            }
            boolean changed = false;
            for (CarSignals cs : scratch.values()) {
                CarSignals.Applied a = cs.apply(r.signalId, r.carTimeMs, r.value);
                if (a.windowClosed || a.latestUpdated) changed = true;
            }
            if (overlap || !changed) continue;
            EventRule.Form form = null;
            for (EventRule.Form f : rule.forms) {
                if (scratchRunnable(f, scratch.get(f.name), r.carTimeMs)) { form = f; break; }
            }
            if (form == null) continue;
            CarSignals cs = scratch.get(form.name);
            CriticalEventEvaluator.TermMatch tm = CriticalEventEvaluator.firstMatch(form, cs);
            if (tm == null) continue;
            if (confirmCarTrigger(vehicleId, rule, rs, form, tm, cs, r.carTimeMs, now, ctx, samples, catalog,
                    campaign, applied)) {
                markCarTriggerApplied(rule, newestApplied);
            }
            return;
        }
        recordUnconfirmedTrigger(vehicleId, rule, campaign, gate.newestValidCarMs, applied, now);
    }

    /** Overlap state (c1 W2): advanced by confirmed triggers only ({@link #recheckCarTrigger}). */
    private void markCarTriggerApplied(EventRule rule, long newestApplied) throws Exception {
        if (newestApplied != Long.MIN_VALUE) carTriggerAppliedMap.put(rule.eventId, newestApplied);
    }

    /** The rule's inputs by signal ID, first form's input first (validity bounds are per signal). */
    private static Map<Integer, EventRule.Input> carTriggerInputs(EventRule rule) {
        Map<Integer, EventRule.Input> inputBySignal = new LinkedHashMap<>();
        for (EventRule.Form form : rule.forms) {
            for (EventRule.Input inp : form.inputs) inputBySignal.putIfAbsent(inp.signalId, inp);
        }
        return inputBySignal;
    }

    /**
     * A passed car-trigger gate ({@link #carTriggerSamplesIfFresh}): the kept input samples and the car time of the
     * newest one that passes {@link EventRule.Input#isValid} (the unconfirmed history item's trigger car time,
     * security t75 S1).
     */
    private static final class CarTriggerGate {
        final RecordReader.Samples read;
        final long newestValidCarMs;

        CarTriggerGate(RecordReader.Samples read, long newestValidCarMs) {
            this.read = read;
            this.newestValidCarMs = newestValidCarMs;
        }
    }

    /**
     * The car-trigger gate (security t71 c1 W1, t71 c2 S1, review/security t75): reads the rule's input samples
     * ({@link RecordReader#readSamples}, so future, NaN/infinite and duplicate samples are already dropped) and gates
     * on the newest kept one that passes {@link EventRule.Input#isValid}, not the record's {@code vehicleTime}: a
     * non-input field sample ahead of the clock in an honest upload doesn't refuse the trigger, and a fresh
     * out-of-range sample (which the re-check drops) can't carry older valid samples through. The gate means "fresh
     * valid input evidence". Refused (null, {@code CarTriggerStale}, nothing read further, written or changed) when
     * that sample is more than {@link #FRESHNESS_CUTOFF_MS} old, or when no valid input sample is kept: no valid
     * sample means no fresh input evidence, the same answer as a stale one, and nothing the re-check could confirm
     * ({@code CarTriggerRefused} stays the row-level refusal: no bound, no re-check type).
     */
    private CarTriggerGate carTriggerSamplesIfFresh(EventRule rule, JsonNode jn, SignalCatalog catalog, long now) {
        Map<Integer, EventRule.Input> inputBySignal = carTriggerInputs(rule);
        RecordReader.Samples read = RecordReader.readSamples(jn, catalog, inputBySignal.keySet(), now,
                FUTURE_TOLERANCE_MS);
        long newest = Long.MIN_VALUE;
        for (Map.Entry<Integer, List<RecordReader.Reading>> e : read.bySignal.entrySet()) {
            EventRule.Input inp = inputBySignal.get(e.getKey());
            List<RecordReader.Reading> list = e.getValue();
            for (int i = list.size() - 1; i >= 0; i--) { // lists are in car-time order: newest valid first
                RecordReader.Reading r = list.get(i);
                if (inp != null && inp.isValid(r.value)) {
                    newest = Math.max(newest, r.carTimeMs);
                    break;
                }
            }
        }
        // Defensive bound (review t75 S2): readSamples already drops samples past now + FUTURE_TOLERANCE_MS, so this
        // arm can't be reached today; it fails closed if that bound ever changes (equivalent mutant, recorded).
        if (newest == Long.MIN_VALUE || now - newest > FRESHNESS_CUTOFF_MS || newest - now > FUTURE_TOLERANCE_MS) {
            carTriggerStaleCounter.inc();
            return null;
        }
        return new CarTriggerGate(read, newest);
    }

    /**
     * A car trigger whose record S5 rate limited (the rule loop doesn't run): the re-check alone, on the car's episode
     * cache (rehydrated first if empty), with the powertrain gate as the loop applies it. In order: S5 limits only
     * records at or after the car's newest car time.
     */
    private void carTriggerOnly(String vehicleId, EventRule rule, JsonNode jn, long recordCarTime, long now,
                                Context ctx, SignalCatalog catalog) throws Exception {
        CarTriggerGate gate = carTriggerSamplesIfFresh(rule, jn, catalog, now);
        if (gate == null) return; // before the rehydrate: no state change
        if (!rule.powertrains.isEmpty()) {
            String pt = null;
            try { pt = powertrainSource.powertrainOf(vehicleId); } catch (Exception ignored) {}
            if (pt != null && !rule.powertrains.contains(pt)) return;
        }
        if (rehydratedState.value() == null) rehydrate(vehicleId, ctx);
        RuleState rs = ruleStateMap.get(rule.eventId);
        if (rs == null) rs = new RuleState();
        recheckCarTrigger(vehicleId, rule, rs, jn, now, ctx, catalog, gate, new HashSet<>());
        ruleStateMap.put(rule.eventId, rs);
    }

    /**
     * A confirmed car trigger through stage 1's match path ({@link #recheckCarTrigger}). Notified (or promoted) on the
     * completing sample's freshness alone (review t71 c1 W1): the record-level in-order check guards the car's live
     * windows, which the re-check never touches, so a newer feed record that arrived first must not hold back a P0
     * the car's own samples confirm. The cloud path keeps {@code fresh && inOrder}. Returns whether the match counts
     * as confirmed for the overlap state: it opened or promoted the episode, or the episode was already notified.
     */
    private boolean confirmCarTrigger(String vehicleId, EventRule rule, RuleState rs, EventRule.Form form,
                                   CriticalEventEvaluator.TermMatch tm, CarSignals cs, long completingCarTime,
                                   long now, Context ctx, List<RecordReader.Reading> samples,
                                   SignalCatalog catalog, String campaign, int applied) throws Exception {
        if (!rs.hasOpenEpisode) {
            Map<String, Object> attrs = new LinkedHashMap<>();
            attrs.put("campaignSyncId", campaign);
            attrs.put("carTriggerSampleCount", applied);
            openOnMatch(vehicleId, rule, rs, form, tm, cs, completingCarTime, true, now, ctx, samples, catalog,
                    TRIGGER_CAR, attrs);
            return rs.hasOpenEpisode;
        } else if (!rs.notified) {
            if (!isFresh(now, completingCarTime)) return false; // not promotable
            if (onsetSuppresses(rule, now)) return false; // latch onset already alerted: never notify again
            try {
                if (store.promote(vehicleId, rule.eventId, rs.episodeKey, now)) {
                    rs.notified = true;
                    markOnsetAlerted(rule, rs.expiresAtMs, now);
                    return true;
                }
                rehydratedState.clear();
            } catch (EpisodeStoreException e) {
                writeFailuresCounter.inc();
            }
            return false;
        }
        return true; // notified episode: the one marker already alerted
    }

    /**
     * A car trigger the cloud rule didn't confirm (D6): counted ({@code CarTriggerNotConfirmed}) and recorded on the
     * car's one history item for the event ({@link EpisodeStore#putUnconfirmedCarTrigger}: its own sort-key prefix,
     * never a marker, never notified or promoted). Throttled in processing time (security t71 c1 W1): at most one
     * write per car and event per {@link #carTriggerMinIntervalMs}; a trigger inside that counts
     * {@code CarTriggerHistoryThrottled} and is added to the next write's {@code count}. Logged (event and campaign,
     * no car ID, S18) only when written. A failed write counts {@code CarTriggerHistoryWriteFailures} and is not
     * retried (the store's own bounded retries only); its trigger stays in the pending count; it never blocks the
     * record.
     */
    private void recordUnconfirmedTrigger(String vehicleId, EventRule rule, String campaign, long triggerCarMs,
                                          int applied, long now) throws Exception {
        carTriggerNotConfirmedCounter.inc();
        Long lastWrite = carTriggerHistoryAtMap.get(rule.eventId);
        Long pendingBefore = carTriggerHistoryPendingMap.get(rule.eventId);
        long pending = (pendingBefore == null ? 0L : pendingBefore) + 1;
        if (lastWrite != null && now - lastWrite < carTriggerMinIntervalMs(rule)) {
            carTriggerHistoryThrottledCounter.inc();
            carTriggerHistoryPendingMap.put(rule.eventId, pending);
            return;
        }
        carTriggerHistoryAtMap.put(rule.eventId, now);
        LOG.info("CriticalEventEngine: car trigger not confirmed (event {}, campaign {}, {} samples applied)",
                rule.eventId, campaign, applied);
        try {
            store.putUnconfirmedCarTrigger(new EpisodeStore.UnconfirmedCarTrigger(vehicleId, rule.eventId,
                    triggerCarMs, campaign, applied, CAR_TRIGGER_NOT_CONFIRMED_REASON, now, pending));
            carTriggerHistoryPendingMap.remove(rule.eventId);
        } catch (EpisodeStoreException | RuntimeException e) {
            carTriggerHistoryWriteFailuresCounter.inc();
            carTriggerHistoryPendingMap.put(rule.eventId, pending);
        }
    }

    /** Builds an Episode for opening (cloud trigger, no attributes). */
    private Episode buildEpisode(String vehicleId, EventRule rule, EventRule.Form form,
                                  CriticalEventEvaluator.TermMatch tm, CarSignals cs, CarSignals evidenceCs,
                                  boolean notified, long detectedAtMs, long openedAtCarMs,
                                  long completingArrivalMs, Long completingKafkaTimestampMs,
                                  List<RecordReader.Reading> recordReadings, SignalCatalog catalog,
                                  KnownPlaceLookup.Verdict knownPlace) {
        return buildEpisode(vehicleId, rule, form, tm, cs, evidenceCs, notified, detectedAtMs, openedAtCarMs,
                completingArrivalMs, completingKafkaTimestampMs, recordReadings, catalog, knownPlace,
                Episode.TRIGGER_CLOUD, null);
    }

    /**
     * Builds an Episode for opening. {@code trigger} is {@link Episode#TRIGGER_CLOUD} or {@link #TRIGGER_CAR};
     * {@code attributes} (null → none) are written as top-level item attributes ({@link Episode#attributes}).
     */
    private Episode buildEpisode(String vehicleId, EventRule rule, EventRule.Form form,
                                  CriticalEventEvaluator.TermMatch tm, CarSignals cs, CarSignals evidenceCs,
                                  boolean notified, long detectedAtMs, long openedAtCarMs,
                                  long completingArrivalMs, Long completingKafkaTimestampMs,
                                  List<RecordReader.Reading> recordReadings, SignalCatalog catalog,
                                  KnownPlaceLookup.Verdict knownPlace, String trigger,
                                  Map<String, Object> attributes) {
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

        // Hold rules (stage 2a): one entry per signal the matched term reads (latest-value and windowed), at the
        // completing record's reading, window "hold", windowStartMs = the hold's start car time. Empty for
        // window rules, so their evidence is unchanged.
        // Point-only condition terms (no window, not a hold, e.g. running_dry_soc's `signal(276) <= 3 AND
        // signal(66) > 8.05`) get the same one-entry-per-signal evidence, window "point", windowStartMs = the
        // completing car time (issue 2026-12-14-ce-point-condition-empty-evidence). Terms with a window keep
        // window-only evidence, unchanged.
        boolean holdBranch = isHold(rule) && tm.isHold();
        boolean pointOnly = !holdBranch && uniq.isEmpty();
        // Absence rows (review S1): window "absence", windowStartMs = lastTrueCarMs (when the silence began).
        boolean absence = isAbsence(rule);
        List<Episode.EvidenceReading> holdEvidence = holdBranch
                ? holdEvidence(form, term, tm.holdStartCarMs, cs, recordReadings, catalog, "hold")
                : pointOnly
                        ? holdEvidence(form, term, absence ? openedAtCarMs - form.absenceMs : openedAtCarMs, cs,
                                recordReadings, catalog, absence ? "absence" : "point")
                        : Collections.<Episode.EvidenceReading>emptyList();
        totalEvidenceCount += holdEvidence.size();

        // Split budget across signals; redistribute unused quota (hold entries are taken first)
        int budget = Math.max(0, Episode.EVIDENCE_MAX_READINGS - holdEvidence.size());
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
        if (!holdEvidence.isEmpty()) {
            int holdTaken = Math.min(holdEvidence.size(), Episode.EVIDENCE_MAX_READINGS);
            evidence.addAll(holdEvidence.subList(0, holdTaken));
            // Stable: window entries keep their order among equal (signalId, carTimeMs)
            evidence.sort(Comparator.<Episode.EvidenceReading>comparingInt(r -> r.signalId)
                    .thenComparingLong(r -> r.carTimeMs));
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
                evidence, windows, evidenceTruncated, totalEvidenceCount,
                trigger, resolveAlertGroup(rule.alertGroup, tm.label), knownPlace, attributes);
    }

    /**
     * Hold evidence: for each signal the matched term reads (sorted by signal ID), the completing record's valid
     * reading of it (the newest when the record carries several), else the rule state's latest value and
     * {@link CarSignals#lastSeenCarMs}. A record reading older than the state's {@code lastSeenCarMs} for that signal
     * is skipped: an FW record carries per-signal sample times, so one signal's sample can be late inside an in-order
     * record, and {@link CarSignals#apply} then leaves {@code latest} alone, so the term never read it. Window label
     * {@code "hold"}, {@code windowStartMs} = {@code holdStartCarMs}. A signal with no value at all is left out.
     *
     * <p>A mixed hold+window term (a hold term that also reads a window, e.g. {@code last_window_avg(signal(56),
     * 60000)}) lists its windowed signal twice: the closed windows' readings ({@code "last"}/{@code "prev"}) and one
     * {@code "hold"} entry, and {@code evidenceCount} counts both. The two never carry the same reading, because of
     * the late-reading skip above: the hold entry's car time is the state's {@code lastSeenCarMs} (a record reading at
     * that car time is the one just applied, or a deduplicated redelivery of it), and {@link WindowState#add} always
     * places the newest applied reading in the collecting window, not in {@code last}/{@code prev}. Without the skip,
     * a late sample already in {@code last}/{@code prev} would be listed again as the hold entry. Hold entries are
     * taken from the 100-reading budget first. {@code windowLabel} is {@code "hold"} for a hold match and
     * {@code "point"} for a point-only condition term, whose {@code holdStartCarMs} argument is the completing car
     * time.
     */
    private static List<Episode.EvidenceReading> holdEvidence(EventRule.Form form, EventRule.Term term,
                                                              long holdStartCarMs, CarSignals cs,
                                                              List<RecordReader.Reading> recordReadings,
                                                              SignalCatalog catalog, String windowLabel) {
        Set<Integer> sigs = new TreeSet<>();
        collectAllSignals(term.ast, sigs);
        Map<Integer, EventRule.Input> inputs = new HashMap<>();
        for (EventRule.Input inp : form.inputs) inputs.putIfAbsent(inp.signalId, inp);
        List<Episode.EvidenceReading> out = new ArrayList<>();
        for (int sigId : sigs) {
            RecordReader.Reading best = null;
            if (recordReadings != null) {
                EventRule.Input inp = inputs.get(sigId);
                long stateSeen = cs != null ? cs.lastSeenCarMs(sigId) : -1L;
                for (RecordReader.Reading r : recordReadings) {
                    if (r.signalId != sigId || inp == null || !inp.isValid(r.value)) continue;
                    // A late per-signal sample (older than the state's newest reading) was not applied and the
                    // term didn't read it: fall back to the state's latest value below.
                    if (r.carTimeMs < stateSeen) continue;
                    if (best == null || r.carTimeMs > best.carTimeMs) best = r;
                }
            }
            if (best != null) {
                out.add(new Episode.EvidenceReading(sigId, best.field, best.carTimeMs, best.value,
                        windowLabel, holdStartCarMs));
                continue;
            }
            Double latest = cs != null ? cs.latest(sigId) : null;
            long seen = cs != null ? cs.lastSeenCarMs(sigId) : -1L;
            if (latest == null || seen < 0) continue;
            out.add(new Episode.EvidenceReading(sigId, getFieldForSignal(sigId, recordReadings, catalog), seen,
                    latest, windowLabel, holdStartCarMs));
        }
        return out;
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
