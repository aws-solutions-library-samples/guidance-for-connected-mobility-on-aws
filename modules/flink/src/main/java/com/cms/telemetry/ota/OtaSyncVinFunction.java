// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;

import org.apache.flink.api.common.state.BroadcastState;
import org.apache.flink.api.common.state.MapStateDescriptor;
import org.apache.flink.api.common.state.ReadOnlyBroadcastState;
import org.apache.flink.api.common.state.ValueState;
import org.apache.flink.api.common.state.ValueStateDescriptor;
import org.apache.flink.api.common.typeinfo.TypeInformation;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.configuration.Configuration;
import org.apache.flink.streaming.api.functions.co.KeyedBroadcastProcessFunction;
import org.apache.flink.util.Collector;

import com.cms.telemetry.ota.OtaSyncProcessor.Campaign;
import com.cms.telemetry.ota.OtaSyncProcessor.CarState;
import com.cms.telemetry.ota.OtaSyncProcessor.Kind;
import com.cms.telemetry.ota.OtaSyncProcessor.Outcome;
import com.cms.telemetry.ota.OtaSyncProcessor.Signal;
import com.cms.telemetry.ota.OtaSyncProcessor.VinStage;
import com.cms.telemetry.ota.OtaSyncRecords.Broadcast;
import com.cms.telemetry.ota.OtaSyncRecords.CampaignRow;
import com.cms.telemetry.ota.OtaSyncRecords.Candidate;
import com.cms.telemetry.ota.OtaSyncRecords.CarEvent;
import com.cms.telemetry.ota.OtaSyncRecords.Control;

import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.QueryRequest;

/**
 * VIN-keyed stage of the OTA sync app wrapping {@link VinStage} (spec "Flink apps" item 2, D8, D27 W1, D30). Keyed
 * state: the car's inventory, its terminal campaigns and a short-lived cache of its LKS {@code SIGNAL#} items.
 * Broadcast state: RUNNING campaign rows and the latest {@code ota-control} record per compacted key.
 */
public class OtaSyncVinFunction extends KeyedBroadcastProcessFunction<String, CarEvent, Broadcast, Candidate> {

    private static final long serialVersionUID = 1L;

    /**
     * Campaign rows by campaignId (shared by both keyed stages): RUNNING rows, and HALTED or no-longer-listed rows
     * kept for checkin {@code HOLD}s only ({@link CampaignRow#isRunning}).
     */
    public static final MapStateDescriptor<String, CampaignRow> CAMPAIGNS = new MapStateDescriptor<>(
            "ota-sync-campaigns", Types.STRING, TypeInformation.of(CampaignRow.class));
    /** Latest {@code ota-control} record per compacted key (D30), shared by both keyed stages. */
    public static final MapStateDescriptor<String, Control> CONTROL = new MapStateDescriptor<>(
            "ota-sync-control", Types.STRING, TypeInformation.of(Control.class));

    // VIN-keyed state (R-C2: no Kryo; a map is Flink's MapSerializer, which reads back a HashMap).
    /** targetId -> installed version from the last {@code ota-inventory}. */
    @SuppressWarnings({"unchecked", "rawtypes"})
    static final ValueStateDescriptor<HashMap<String, String>> INSTALLED = new ValueStateDescriptor<>("installed",
            (TypeInformation) Types.MAP(Types.STRING, Types.STRING));
    /** campaignIds terminal for the car, from {@code ota-vehicle-status}. */
    static final ValueStateDescriptor<HashSet<String>> TERMINAL = new ValueStateDescriptor<>("terminal",
            OtaTypes.stringSet());
    /** LKS signal id -> latest item. */
    @SuppressWarnings({"unchecked", "rawtypes"})
    static final ValueStateDescriptor<HashMap<Integer, Signal>> SIGNALS = new ValueStateDescriptor<>("signals",
            (TypeInformation) Types.MAP(Types.INT, TypeInformation.of(Signal.class)));
    static final ValueStateDescriptor<Long> SIGNALS_READ_AT_MS = new ValueStateDescriptor<>("signalsReadAtMs",
            Types.LONG);
    static final ValueStateDescriptor<String> TIME_ZONE = new ValueStateDescriptor<>("timeZone", Types.STRING);
    static final ValueStateDescriptor<Long> CAR_READ_AT_MS = new ValueStateDescriptor<>("carReadAtMs", Types.LONG);

    private final String lksTable;
    private final String region;
    private final long signalCacheMs;
    private final long defaultSignalFreshnessMs;
    private final String vehiclesTable;
    private final String vehicleStatusTable;
    private final CarReader injectedReader;
    private final SignalReader injectedSignals;

    /** {@code ota-vehicle-status} states after which a campaign is skipped for the car (spec "Flink apps" item 2). */
    public static final java.util.Set<String> TERMINAL_STATES = java.util.Collections.unmodifiableSet(
            new HashSet<>(java.util.Arrays.asList("INSTALLED", "ROLLED_BACK", "FAILED", "CANCELLED")));

    /** Reads a car's registry time zone and terminal campaigns; injected in tests. */
    public interface CarReader extends java.io.Serializable {
        /** The registry row's raw {@code timeZone}, or null. */
        String timeZone(String vin) throws Exception;

        /** campaignIds whose {@code ota-vehicle-status} row for the car is in a {@link #TERMINAL_STATES} state. */
        java.util.Set<String> terminalCampaigns(String vin) throws Exception;
    }

    /** Reads a car's LKS {@code SIGNAL#} items (signal id -> latest); injected in tests. */
    public interface SignalReader extends java.io.Serializable {
        HashMap<Integer, Signal> signals(String vin) throws Exception;
    }

    private transient ValueState<HashMap<String, String>> installed;
    private transient ValueState<HashSet<String>> terminal;
    private transient ValueState<HashMap<Integer, Signal>> signals;
    private transient ValueState<Long> signalsReadAtMs;
    private transient ValueState<String> timeZone;
    private transient ValueState<Long> carReadAtMs;
    private transient CarReader reader;
    private transient SignalReader signalReader;
    private transient DynamoDbClient ddb;
    private transient OtaMetrics metrics;
    private transient VinStage stage;

    public OtaSyncVinFunction(String lksTable, String region, long signalCacheMs, long defaultSignalFreshnessMs) {
        this(lksTable, region, signalCacheMs, defaultSignalFreshnessMs, "", "");
    }

    /**
     * @param vehiclesTable      vehicle registry table (pk {@code vehicleId} = VIN) read for {@code timeZone}; empty
     *                           means no time zone is known (install-window campaigns refuse, D8)
     * @param vehicleStatusTable {@code ota-vehicle-status} table (pk {@code vin}, sk {@code campaignId}) read for
     *                           terminal states; empty means none is known
     */
    public OtaSyncVinFunction(String lksTable, String region, long signalCacheMs, long defaultSignalFreshnessMs,
            String vehiclesTable, String vehicleStatusTable) {
        this(lksTable, region, signalCacheMs, defaultSignalFreshnessMs, vehiclesTable, vehicleStatusTable, null);
    }

    /** Test seam: {@code reader} replaces the registry and status-table reads. */
    OtaSyncVinFunction(String lksTable, String region, long signalCacheMs, long defaultSignalFreshnessMs,
            String vehiclesTable, String vehicleStatusTable, CarReader reader) {
        this(lksTable, region, signalCacheMs, defaultSignalFreshnessMs, vehiclesTable, vehicleStatusTable, reader,
                null);
    }

    /** Test seam: {@code reader} and {@code signalReader} replace the DynamoDB reads. */
    OtaSyncVinFunction(String lksTable, String region, long signalCacheMs, long defaultSignalFreshnessMs,
            String vehiclesTable, String vehicleStatusTable, CarReader reader, SignalReader signalReader) {
        if (lksTable == null || lksTable.isEmpty()) {
            throw new IllegalArgumentException("lks.vehicle.state.table is empty");
        }
        if (region == null || region.isEmpty()) {
            throw new IllegalArgumentException("aws.region is empty");
        }
        this.lksTable = lksTable;
        this.region = region;
        this.signalCacheMs = signalCacheMs;
        this.defaultSignalFreshnessMs = defaultSignalFreshnessMs;
        this.vehiclesTable = vehiclesTable == null ? "" : vehiclesTable;
        this.vehicleStatusTable = vehicleStatusTable == null ? "" : vehicleStatusTable;
        this.injectedReader = reader;
        this.injectedSignals = signalReader;
    }

    @Override
    public void open(Configuration parameters) throws Exception {
        super.open(parameters);
        installed = getRuntimeContext().getState(INSTALLED);
        terminal = getRuntimeContext().getState(TERMINAL);
        signals = getRuntimeContext().getState(SIGNALS);
        signalsReadAtMs = getRuntimeContext().getState(SIGNALS_READ_AT_MS);
        timeZone = getRuntimeContext().getState(TIME_ZONE);
        carReadAtMs = getRuntimeContext().getState(CAR_READ_AT_MS);
        ddb = DynamoDbClient.builder().region(Region.of(region)).build();
        reader = injectedReader != null ? injectedReader : new DynamoCarReader(ddb, vehiclesTable, vehicleStatusTable);
        signalReader = injectedSignals != null ? injectedSignals : this::readSignals;
        OtaMetrics flink = new OtaSyncMetrics.Flink(getRuntimeContext().getMetricGroup());
        metrics = metrics(flink);
        stage = new VinStage(OtaSyncMetrics.BOUND);
    }

    @Override
    public void close() throws Exception {
        if (ddb != null) {
            ddb.close();
        }
        super.close();
    }

    @Override
    public void processElement(CarEvent ev, ReadOnlyContext ctx, Collector<Candidate> out) throws Exception {
        if (ev.isInventory()) {
            installed.update(new HashMap<>(ev.installed));
            return;
        }
        long now = ctx.currentProcessingTime();
        List<Campaign> running = runningFor(ev.vin, ctx.getBroadcastState(CAMPAIGNS), ctx.getBroadcastState(CONTROL));
        if (running.isEmpty()) {
            return;
        }
        OtaMetrics prev = OtaSyncMetrics.bind(metrics);
        try {
            CarState car = carStateFor(ev.vin, now);
            for (Outcome o : stage.onCheckin(ev.vin, ev.checkinMs, now, car, running)) {
                if (o.kind == Kind.CANDIDATE) {
                    out.collect(new Candidate(o.vin, o.campaignId, o.wave, false, 0L));
                } else if (o.kind == Kind.HOLD) {
                    out.collect(new Candidate(o.vin, o.campaignId, o.wave, true, o.holdIssuedAtMs));
                } else if (o.kind == Kind.CANCEL) {
                    out.collect(Candidate.cancel(o.vin, o.campaignId, o.wave, o.cancelIssuedAtMs));
                }
            }
        } finally {
            OtaSyncMetrics.restore(prev);
        }
    }

    /**
     * Per campaign, the VIN -> wave map of one {@link CampaignRow} object: transient operator memory, not state (no
     * codec change), rebuilt only when a new row object arrives (a refresh pass or a restore), not on every checkin.
     */
    private transient Map<String, Object[]> assignments;
    /** Assignment maps built since open; tests read it. */
    transient int assignmentBuilds;

    @SuppressWarnings("unchecked")
    Map<String, Integer> assignmentFor(CampaignRow row) {
        if (assignments == null) {
            assignments = new HashMap<>();
        }
        Object[] cached = assignments.get(row.campaignId);
        if (cached != null && cached[0] == row) {
            return (Map<String, Integer>) cached[1];
        }
        Map<String, Integer> a = java.util.Collections.unmodifiableMap(row.assignment());
        assignmentBuilds++;
        assignments.put(row.campaignId, new Object[] {row, a});
        return a;
    }

    /**
     * Campaigns whose assignment names {@code vin}, with halts, opens and the cancel applied (D30). A cancelled
     * campaign (a stored {@code CampaignCancelled}) is returned whatever its row's status, so the VIN stage yields
     * {@code CANCEL} at every checkin of the car (security cycle 1 W1). Otherwise a RUNNING row is returned as is, and
     * any other row (HALTED, CANCELLED, or no longer listed by the refresh) only when {@code vin}'s wave is halted in
     * it, so the VIN stage yields that wave's {@code HOLD} and nothing else: no {@code CANDIDATE} unless RUNNING
     * (D27 W1).
     */
    List<Campaign> runningFor(String vin, ReadOnlyBroadcastState<String, CampaignRow> rows,
            ReadOnlyBroadcastState<String, Control> control) throws Exception {
        Map<String, List<Control>> byCampaign = new HashMap<>();
        for (Map.Entry<String, Control> e : control.immutableEntries()) {
            byCampaign.computeIfAbsent(e.getValue().campaignId, k -> new ArrayList<>()).add(e.getValue());
        }
        List<Campaign> out = new ArrayList<>();
        for (Map.Entry<String, CampaignRow> e : rows.immutableEntries()) {
            CampaignRow row = e.getValue();
            Map<String, Integer> assignment = assignmentFor(row);
            if (!assignment.containsKey(vin)) {
                continue;
            }
            Campaign c = new Campaign(row.campaignId, row.fromVersions, assignment, row.includeLateJoiners,
                    row.signalFreshnessMs > 0 ? row.signalFreshnessMs : defaultSignalFreshnessMs,
                    row.hasInstallWindow);
            boolean cancelled = false;
            long cancelIssuedAtMs = 0L;
            for (Control r : byCampaign.getOrDefault(row.campaignId, List.of())) {
                if (Control.WAVE_HALTED.equals(r.type)) {
                    c = stage.onWaveHalted(c, r.wave, r.holdIssuedAtMs);
                } else if (Control.WAVE_OPENED.equals(r.type)) {
                    c = stage.onWaveOpened(c, r.wave, r.issuedAtMs);
                } else if (Control.CAMPAIGN_CANCELLED.equals(r.type) && r.issuedAtMs > 0) {
                    cancelled = true;
                    cancelIssuedAtMs = Math.max(cancelIssuedAtMs, r.issuedAtMs);
                }
            }
            if (cancelled) {
                out.add(stage.onCampaignCancelled(c, cancelIssuedAtMs));
                continue;
            }
            if (row.isRunning() || c.haltedWaves.containsKey(assignment.get(vin))) {
                out.add(c);
            }
        }
        return out;
    }

    /** The car's state for this checkin; the registry and status-table reads are cached for {@code signalCacheMs}. */
    private CarState carStateFor(String vin, long now) throws Exception {
        Long readAt = carReadAtMs.value();
        if (readAt == null || now - readAt >= signalCacheMs) {
            // Two independent reads (issue 2026-12-14-ota-sync-timezone-reserved-word): a failed time-zone read must
            // not also skip the terminal-campaign refresh. A failure keeps the last value and retries next checkin;
            // an unknown time zone stays null, so windowed campaigns refuse (D8).
            boolean ok = true;
            try {
                timeZone.update(validTimeZone(reader.timeZone(vin)));
            } catch (Exception e) {
                ok = false;
                carReadFailed("time zone", vin, e);
            }
            try {
                terminal.update(new HashSet<>(reader.terminalCampaigns(vin)));
            } catch (Exception e) {
                ok = false;
                carReadFailed("terminal campaigns", vin, e);
            }
            if (ok) {
                carReadAtMs.update(now);
            }
        }
        return new CarState(installed.value(), terminal.value(), signalsFor(vin, now), timeZone.value());
    }

    /** The operator's metrics; a test subclass may wrap {@code flink} to record what is counted. */
    OtaMetrics metrics(OtaMetrics flink) {
        return flink;
    }

    private void carReadFailed(String what, String vin, Exception e) {
        metrics.inc(OtaSyncMetrics.CAR_READ_FAILED);
        org.slf4j.LoggerFactory.getLogger(OtaSyncVinFunction.class)
                .warn("OTA car read failed ({}) vin={}: {}", what, vin, e.getMessage());
    }

    /** {@code raw} when it is a valid IANA region id (e.g. {@code Europe/Berlin}), else null (fail closed, D8). */
    static String validTimeZone(String raw) {
        if (raw == null || raw.isEmpty()) {
            return null;
        }
        try {
            // Region ids only (Europe/Berlin, Etc/UTC); a bare offset such as "+02:00" is not an IANA zone.
            return java.time.ZoneId.of(raw) instanceof java.time.ZoneOffset ? null : raw;
        } catch (java.time.DateTimeException e) {
            return null;
        }
    }

    /** The registry item's {@code timeZone} string, or null. */
    static String timeZoneFrom(Map<String, AttributeValue> item) {
        if (item == null) {
            return null;
        }
        AttributeValue v = item.get("timeZone");
        return v == null ? null : v.s();
    }

    /** campaignIds of {@code ota-vehicle-status} items whose {@code state} is terminal. */
    static java.util.Set<String> terminalFrom(Iterable<Map<String, AttributeValue>> items) {
        java.util.Set<String> out = new HashSet<>();
        for (Map<String, AttributeValue> item : items) {
            AttributeValue cid = item.get("campaignId");
            AttributeValue state = item.get("state");
            if (cid != null && cid.s() != null && state != null && TERMINAL_STATES.contains(state.s())) {
                out.add(cid.s());
            }
        }
        return out;
    }

    /** {@link CarReader} over DynamoDB; an empty table name reads nothing. */
    static final class DynamoCarReader implements CarReader {
        private static final long serialVersionUID = 1L;
        private final transient DynamoDbClient ddb;
        private final String vehiclesTable;
        private final String statusTable;

        /** {@code timeZone} is a DynamoDB reserved word (TIMEZONE), so it goes through an expression attribute name. */
        static final String TIME_ZONE_PROJECTION = "#tz";
        static final Map<String, String> TIME_ZONE_NAMES = Map.of("#tz", "timeZone");

        DynamoCarReader(DynamoDbClient ddb, String vehiclesTable, String statusTable) {
            this.ddb = ddb;
            this.vehiclesTable = vehiclesTable;
            this.statusTable = statusTable;
        }

        @Override
        public String timeZone(String vin) {
            if (vehiclesTable.isEmpty()) {
                return null;
            }
            return timeZoneFrom(ddb.getItem(software.amazon.awssdk.services.dynamodb.model.GetItemRequest.builder()
                    .tableName(vehiclesTable)
                    .key(Map.of("vehicleId", AttributeValue.builder().s(vin).build()))
                    .projectionExpression(TIME_ZONE_PROJECTION)
                    .expressionAttributeNames(TIME_ZONE_NAMES)
                    .build()).item());
        }

        @Override
        public java.util.Set<String> terminalCampaigns(String vin) {
            if (statusTable.isEmpty()) {
                return java.util.Collections.emptySet();
            }
            QueryRequest q = QueryRequest.builder()
                    .tableName(statusTable)
                    .keyConditionExpression("vin = :v")
                    .expressionAttributeValues(Map.of(":v", AttributeValue.builder().s(vin).build()))
                    .projectionExpression("campaignId, #s")
                    .expressionAttributeNames(Map.of("#s", "state"))
                    .build();
            return terminalFrom(ddb.queryPaginator(q).items());
        }
    }

    private Map<Integer, Signal> signalsFor(String vin, long now) throws Exception {
        Long readAt = signalsReadAtMs.value();
        HashMap<Integer, Signal> cached = signals.value();
        if (cached != null && readAt != null && now - readAt < signalCacheMs) {
            return cached;
        }
        HashMap<Integer, Signal> fresh;
        try {
            fresh = signalReader.signals(vin);
        } catch (Exception e) {
            // A throttle or timeout must not restart the job (that would also delay every halt's HOLDs). Unknown
            // signals fail closed: the VIN stage refuses RULES_UNKNOWN, while a halted wave still yields HOLD.
            metrics.inc(OtaSyncMetrics.LKS_READ_FAILED);
            org.slf4j.LoggerFactory.getLogger(OtaSyncVinFunction.class)
                    .warn("OTA LKS signal read failed vin={}: {}", vin, e.getMessage());
            return null;
        }
        signals.update(fresh);
        signalsReadAtMs.update(now);
        return fresh;
    }

    /** Reads the car's LKS {@code SIGNAL#<id>} items ({@code value}, {@code carTimeMs}) from the vehicle-state table. */
    private HashMap<Integer, Signal> readSignals(String vin) {
        HashMap<Integer, Signal> out = new HashMap<>();
        Map<String, AttributeValue> values = Map.of(
                ":v", AttributeValue.builder().s(vin).build(),
                ":p", AttributeValue.builder().s("SIGNAL#").build());
        QueryRequest q = QueryRequest.builder()
                .tableName(lksTable)
                .keyConditionExpression("vin = :v AND begins_with(sk, :p)")
                .expressionAttributeValues(values)
                .build();
        for (Map<String, AttributeValue> item : ddb.queryPaginator(q).items()) {
            Signal s = toSignal(item);
            if (s != null) {
                out.put(Integer.parseInt(item.get("sk").s().substring("SIGNAL#".length())), s);
            }
        }
        return out;
    }

    private static Signal toSignal(Map<String, AttributeValue> item) {
        AttributeValue sk = item.get("sk");
        AttributeValue v = item.get("value");
        AttributeValue t = item.get("carTimeMs");
        if (sk == null || v == null || v.n() == null || t == null || t.n() == null) {
            return null;
        }
        try {
            Integer.parseInt(sk.s().substring("SIGNAL#".length()));
            return new Signal(Double.parseDouble(v.n()), Long.parseLong(t.n()));
        } catch (RuntimeException e) {
            return null;
        }
    }

    @Override
    public void processBroadcastElement(Broadcast b, Context ctx, Collector<Candidate> out) throws Exception {
        applyBroadcast(b, ctx.getBroadcastState(CAMPAIGNS), ctx.getBroadcastState(CONTROL));
    }

    /**
     * Stores a broadcast element: the latest control record per key (by its D30 time; a backstop record only when
     * strictly newer than the stored one, prompt 421), a campaign row, a removal. A
     * removed campaign with a stored {@code WaveHalted} or {@code CampaignCancelled} keeps its row, marked
     * {@link OtaSyncRecords#STATUS_GONE}, so checkins of the halted wave still get {@code HOLD} (D27 W1) and checkins
     * of the cancelled campaign's cars still get {@code CANCEL} (security cycle 1 W1); it never admits again.
     */
    static void applyBroadcast(Broadcast b, BroadcastState<String, CampaignRow> rows,
            BroadcastState<String, Control> control) throws Exception {
        if (b.control != null) {
            Control prev = control.get(b.control.key());
            // A backstop record (derived from the campaigns table, prompt 421) replaces only a strictly older one, so
            // it never overwrites the topic record it copies (which may carry holdVins).
            if (prev == null || b.control.latestTime() > prev.latestTime()
                    || (!b.backstop && b.control.latestTime() == prev.latestTime())) {
                control.put(b.control.key(), b.control);
            }
        } else if (b.campaign != null) {
            rows.put(b.campaign.campaignId, b.campaign);
        } else if (b.removedCampaignId != null) {
            CampaignRow row = rows.get(b.removedCampaignId);
            if (row != null && (hasHalt(b.removedCampaignId, control) || hasCancel(b.removedCampaignId, control))) {
                if (!OtaSyncRecords.STATUS_GONE.equals(row.status)) {
                    rows.put(b.removedCampaignId, row.withStatus(OtaSyncRecords.STATUS_GONE));
                }
            } else {
                rows.remove(b.removedCampaignId);
            }
        }
    }

    private static boolean hasCancel(String campaignId, BroadcastState<String, Control> control) throws Exception {
        return control.get(campaignId + "#CANCEL") != null;
    }

    private static boolean hasHalt(String campaignId, BroadcastState<String, Control> control) throws Exception {
        for (Map.Entry<String, Control> e : control.immutableEntries()) {
            if (campaignId.equals(e.getValue().campaignId) && Control.WAVE_HALTED.equals(e.getValue().type)) {
                return true;
            }
        }
        return false;
    }
}
