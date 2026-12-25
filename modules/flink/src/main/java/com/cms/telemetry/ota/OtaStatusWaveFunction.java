// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.util.ArrayList;
import java.util.List;

import org.apache.flink.api.common.state.MapStateDescriptor;
import org.apache.flink.api.common.state.ReadOnlyBroadcastState;
import org.apache.flink.api.common.state.ValueState;
import org.apache.flink.api.common.state.ValueStateDescriptor;
import org.apache.flink.api.common.typeinfo.TypeInformation;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.configuration.Configuration;
import org.apache.flink.streaming.api.functions.co.KeyedBroadcastProcessFunction;
import org.apache.flink.util.Collector;

import com.cms.telemetry.ota.OtaStatusProcessor.CampaignTableWriter;
import com.cms.telemetry.ota.OtaStatusProcessor.Hold;
import com.cms.telemetry.ota.OtaStatusProcessor.Thresholds;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveHalted;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveStage;
import com.cms.telemetry.ota.OtaStatusRecords.ControlOut;
import com.cms.telemetry.ota.OtaStatusRecords.WaveInput;
import com.cms.telemetry.ota.OtaSyncRecords.Control;

import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;

/**
 * {@code (campaignId, wave)}-keyed stage of the OTA status app wrapping {@link WaveStage} (D7, D29, D30). A processing
 * time timer every {@code slideMs} calls {@link WaveStage#evaluate}; a halt it commits is published as a
 * {@code WaveHalted} record to {@code ota-control}, and republished unchanged on every tick until this app reads it
 * back from {@code ota-control} (so a halt is not lost between the row write and delivery, including after a
 * restore). A wave that finished healthy publishes one {@code WaveReady} for the next wave (D28 W1). A wave already
 * halted or cancelled on {@code ota-control} (an operator action, or this app's own record read back) and not reopened
 * by a newer {@code WaveOpened} is not evaluated.
 */
public class OtaStatusWaveFunction extends KeyedBroadcastProcessFunction<String, WaveInput, Control, ControlOut> {

    private static final long serialVersionUID = 1L;

    static final MapStateDescriptor<String, Control> CONTROL = new MapStateDescriptor<>("ota-status-control",
            Types.STRING, TypeInformation.of(Control.class));
    static final ValueStateDescriptor<WaveStage> STAGE = new ValueStateDescriptor<>("wave-stage",
            TypeInformation.of(WaveStage.class));
    static final ValueStateDescriptor<Long> NEXT_TIMER = new ValueStateDescriptor<>("wave-next-timer", Types.LONG);

    private final String campaignsTable;
    private final String region;
    private final Thresholds thresholds;
    private final OtaStatusMembership.Loader membershipLoader;

    private transient OtaStatusMembership.Cache membership;
    private transient ValueState<WaveStage> stage;
    private transient ValueState<Long> nextTimer;
    private transient DynamoDbClient ddb;
    private transient OtaMetrics metrics;
    /**
     * Processing time until which stalls are not counted: {@code stallMs} after {@link #open} (a first start, or a
     * restore after downtime). Transient, not state: every (re)start gets its own grace.
     */
    private transient long stallGraceUntilMs;

    /** No membership source: no wave has a signed VIN count, so no {@code WAVE_READY} is written (fail closed). */
    public OtaStatusWaveFunction(String campaignsTable, String region, Thresholds thresholds) {
        this(campaignsTable, region, thresholds, OtaStatusMembership.NO_MEMBERS);
    }

    /**
     * As above with the waves' signed VIN counts from {@code membershipLoader}: {@code WAVE_READY#<n+1>} needs as many
     * terminal members as wave n's {@code signedVinCount}. Input is members only (the VIN stage drops the rest).
     */
    public OtaStatusWaveFunction(String campaignsTable, String region, Thresholds thresholds,
            OtaStatusMembership.Loader membershipLoader) {
        if (thresholds == null || thresholds.slideMs <= 0 || thresholds.windowMs <= 0) {
            throw new IllegalArgumentException("window and slide must be positive");
        }
        new CampaignTableWriter(campaignsTable); // fail at build time on an empty table name
        this.campaignsTable = campaignsTable;
        this.region = region;
        this.thresholds = thresholds;
        if (membershipLoader == null) {
            throw new IllegalArgumentException("membership loader is required");
        }
        this.membershipLoader = membershipLoader;
    }

    @Override
    public void open(Configuration parameters) throws Exception {
        super.open(parameters);
        stage = getRuntimeContext().getState(STAGE);
        nextTimer = getRuntimeContext().getState(NEXT_TIMER);
        membershipLoader.open();
        membership = new OtaStatusMembership.Cache(membershipLoader);
        ddb = DynamoDbClient.builder().region(Region.of(region)).build();
        metrics = new OtaSyncMetrics.Flink(getRuntimeContext().getMetricGroup());
        long openedAtMs = ((org.apache.flink.streaming.api.operators.StreamingRuntimeContext) getRuntimeContext())
                .getProcessingTimeService().getCurrentProcessingTime();
        stallGraceUntilMs = stallGraceUntil(openedAtMs, thresholds.stallMs);
    }

    /** End of the restore grace for an operator opened at processing time {@code openedAtMs}. */
    static long stallGraceUntil(long openedAtMs, long stallMs) {
        return openedAtMs + stallMs;
    }

    @Override
    public void close() throws Exception {
        if (ddb != null) {
            ddb.close();
        }
        membershipLoader.close();
        super.close();
    }

    @Override
    public void processElement(WaveInput in, ReadOnlyContext ctx, Collector<ControlOut> out) throws Exception {
        WaveStage s = stage.value();
        if (s == null) {
            s = new WaveStage(in.campaignId, in.wave, thresholds, new CampaignTableWriter(campaignsTable),
                    BufferedOutputs.INSTANCE);
        }
        attach(s);
        // Arrival (processing) time: window membership and reopen; in.atMs (Kafka time) only feeds the stall check.
        long arrivedMs = ctx.timerService().currentProcessingTime();
        if (in.state == null) {
            s.onCriticalEvent(in.vin, in.atMs, in.episodeKey, arrivedMs);
        } else {
            // Members only: OtaStatusVinFunction dropped every status whose VIN is not in the wave's signed assignment.
            s.onAdmitted(in.vin);
            s.onCarState(in.vin, in.state, in.atMs, in.carMs, arrivedMs);
        }
        stage.update(s);
        if (nextTimer.value() == null) {
            long t = ctx.timerService().currentProcessingTime() + thresholds.slideMs;
            ctx.timerService().registerProcessingTimeTimer(t);
            nextTimer.update(t);
        }
    }

    @Override
    public void onTimer(long timestamp, OnTimerContext ctx, Collector<ControlOut> out) throws Exception {
        WaveStage s = stage.value();
        nextTimer.clear();
        if (s == null) {
            return;
        }
        attach(s);
        String key = ctx.getCurrentKey();
        int sep = key.lastIndexOf('#');
        String campaignId = key.substring(0, sep);
        Control open = ctx.getBroadcastState(CONTROL).get(key + "#OPEN");
        if (open != null) {
            membership.onAuthorization(campaignId, s.wave, open.issuedAtMs); // a re-signed wave: reload its count
        }
        TimerAction action = timerAction(s, ctx.getBroadcastState(CONTROL), campaignId, key);
        stage.update(s);
        if (action == TimerAction.STOP) {
            return; // campaign cancelled: no timer re-armed
        }
        if (action == TimerAction.EVALUATE) {
            ControlOut record;
            try {
                record = evaluate(s, ddb, timestamp, System::currentTimeMillis, metrics,
                        timestamp >= stallGraceUntilMs);
            } catch (RuntimeException e) {
                if (!OtaStatusRecords.isRetryable(e)) {
                    throw e;
                }
                // Campaign table still unavailable after the retries: no throw from the timer; the next slide
                // re-evaluates (a halt not written now is attempted again then).
                metrics.inc(OtaStatusRecords.CAMPAIGN_TABLE_UNAVAILABLE);
                record = null;
            }
            stage.update(s);
            if (record != null) {
                out.collect(record);
            }
        }
        // Halted or closed waves keep a cheap slide timer so a resume is evaluated without waiting for a car status.
        long t = timestamp + thresholds.slideMs;
        ctx.timerService().registerProcessingTimeTimer(t);
        nextTimer.update(t);
    }

    /** Re-attaches the behaviour objects a stage read from state does not carry (R-C2: state holds data only). */
    private void attach(WaveStage s) {
        s.attach(new CampaignTableWriter(campaignsTable), BufferedOutputs.INSTANCE);
        s.attachMembers((cid, wave, nowMs) -> membership.members(cid, wave, nowMs).signedVinCount);
    }

    /** What one slide tick does with a wave (decided before {@link #evaluate}). */
    enum TimerAction {
        /** Evaluate the window, then re-arm. */
        EVALUATE,
        /** Halted or held on {@code ota-control} and not reopened: re-arm only. */
        REARM,
        /** Campaign cancelled: neither evaluate nor re-arm. */
        STOP
    }

    /**
     * Applies {@code ota-control} to the stage (own halt read back, a newer {@code WaveOpened} clearing a halt, D30) and
     * decides the tick. Static so it is unit-testable without a Flink harness.
     */
    static TimerAction timerAction(WaveStage s, ReadOnlyBroadcastState<String, Control> control, String campaignId,
            String waveKey) throws Exception {
        Control ownHalt = control.get(waveKey + "#HALT");
        if (ownHalt != null) {
            s.confirmHaltPublished(ownHalt.holdIssuedAtMs);
        }
        Control open = control.get(waveKey + "#OPEN");
        if (open != null) {
            s.onReopened(open.issuedAtMs);
        }
        if (!s.haltUnconfirmed() && closedOnControl(control, campaignId, waveKey)) {
            return control.get(campaignId + "#CANCEL") != null ? TimerAction.STOP : TimerAction.REARM;
        }
        return TimerAction.EVALUATE;
    }

    /**
     * Runs {@link WaveStage#evaluate} and returns the {@code ota-control} record to publish, or null: the
     * {@code WaveHalted}, else the {@code WaveReady} for the next wave (one evaluation never emits both: a ready is
     * attempted only when nothing crossed). Static so the topology's control path is unit-testable without a Flink
     * harness.
     */
    static ControlOut evaluate(WaveStage s, DynamoDbClient ddb, long nowMs, java.util.function.LongSupplier clock) {
        return evaluate(s, ddb, nowMs, clock, null);
    }

    /** As {@link #evaluate(WaveStage, DynamoDbClient, long, java.util.function.LongSupplier)}, counting metrics. */
    static ControlOut evaluate(WaveStage s, DynamoDbClient ddb, long nowMs, java.util.function.LongSupplier clock,
            OtaMetrics metrics) {
        return evaluate(s, ddb, nowMs, clock, metrics, true);
    }

    /** As above; {@code countStalls} false inside the restore grace (no car judged stalled). */
    static ControlOut evaluate(WaveStage s, DynamoDbClient ddb, long nowMs, java.util.function.LongSupplier clock,
            OtaMetrics metrics, boolean countStalls) {
        Buffer buf = new Buffer();
        Buffer prev = BUFFER.get();
        BUFFER.set(buf);
        try {
            boolean emitted = s.evaluate(ddb, nowMs, clock, countStalls);
            if (metrics != null) {
                buf.metrics.forEach(metrics::inc);
            }
            if (emitted && buf.halted != null) {
                return OtaStatusRecords.waveHalted(buf.halted, buf.holds);
            }
            return buf.ready;
        } finally {
            BUFFER.set(prev);
        }
    }

    /** True if {@code ota-control} has the campaign cancelled, or the wave halted and not reopened since (D30). */
    static boolean closedOnControl(ReadOnlyBroadcastState<String, Control> control, String campaignId,
            String waveKey) throws Exception {
        if (control.get(campaignId + "#CANCEL") != null) {
            return true;
        }
        Control halt = control.get(waveKey + "#HALT");
        if (halt == null) {
            return false;
        }
        Control open = control.get(waveKey + "#OPEN");
        return open == null || open.issuedAtMs <= halt.holdIssuedAtMs;
    }

    @Override
    public void processBroadcastElement(Control c, Context ctx, Collector<ControlOut> out) throws Exception {
        String key = c.key();
        Control existing = ctx.getBroadcastState(CONTROL).get(key);
        // D30: latest of each key wins by its own time, whatever the arrival order.
        if (existing == null || c.latestTime() >= existing.latestTime()) {
            ctx.getBroadcastState(CONTROL).put(key, c);
        }
    }

    // --------------------------------------------------------------- outputs

    private static final ThreadLocal<Buffer> BUFFER = new ThreadLocal<>();

    /** What one {@link WaveStage#evaluate} call emitted. */
    private static final class Buffer {
        WaveHalted halted;
        ControlOut ready;
        final List<Hold> holds = new ArrayList<>();
        final List<String> metrics = new ArrayList<>();
    }

    /**
     * Stateless {@link OtaStatusProcessor.Outputs} stored inside {@link WaveStage} state: it forwards to the buffer bound
     * around the current {@link #evaluate} call, so a restored stage never holds a stale collector. Outside a call it
     * fails closed (throws) rather than dropping a halt.
     */
    static final class BufferedOutputs implements OtaStatusProcessor.Outputs {
        private static final long serialVersionUID = 1L;
        static final BufferedOutputs INSTANCE = new BufferedOutputs();

        private BufferedOutputs() {
        }

        private static Buffer current() {
            Buffer b = BUFFER.get();
            if (b == null) {
                throw new IllegalStateException("WaveStage output outside evaluate()");
            }
            return b;
        }

        @Override
        public void waveHalted(WaveHalted record) {
            current().halted = record;
        }

        @Override
        public void hold(Hold hold) {
            current().holds.add(hold);
        }

        @Override
        public void waveReady(String campaignId, int waveToOpen, long readyAtMs) {
            current().ready = OtaStatusRecords.waveReady(campaignId, waveToOpen, readyAtMs);
        }

        @Override
        public void metric(String name) {
            current().metrics.add(name);
        }

        private Object readResolve() {
            return INSTANCE;
        }
    }
}
