// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import org.apache.flink.api.common.state.ReadOnlyBroadcastState;
import org.apache.flink.api.common.state.ValueState;
import org.apache.flink.api.common.state.ValueStateDescriptor;
import org.apache.flink.api.common.typeinfo.TypeInformation;
import org.apache.flink.configuration.Configuration;
import org.apache.flink.streaming.api.functions.co.KeyedBroadcastProcessFunction;
import org.apache.flink.util.Collector;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import com.cms.telemetry.ota.OtaSyncRecords.Broadcast;
import com.cms.telemetry.ota.OtaSyncRecords.CampaignRow;
import com.cms.telemetry.ota.OtaSyncRecords.Candidate;
import com.cms.telemetry.ota.OtaSyncRecords.Control;

/**
 * {@code (campaignId, wave)}-keyed stage of the OTA sync app wrapping {@link WaveAdmission} (spec D6, D7, S9 as
 * restated by D30). Admits or re-offers candidates and publishes {@code OFFER}/{@code RESUME}; forwards checkin
 * {@code HOLD}s and {@code CANCEL}s; on a processed {@code WaveHalted} emits a revocation {@code HOLD} for every car
 * admitted after {@code decidedAt}, with the halt's {@code holdIssuedAtMs}, and records {@link OtaMetrics#HALT_PROPAGATION_MS}.
 */
public class OtaSyncWaveFunction
        extends KeyedBroadcastProcessFunction<String, Candidate, Broadcast, OtaOfferSink.Publish> {

    private static final long serialVersionUID = 1L;
    private static final Logger LOG = LoggerFactory.getLogger(OtaSyncWaveFunction.class);

    static final ValueStateDescriptor<WaveAdmission> ADMISSION = new ValueStateDescriptor<>("admission",
            TypeInformation.of(WaveAdmission.class));

    private final double globalRatePerSecond;
    private final int burst;

    private transient ValueState<WaveAdmission> admission;
    private transient OtaMetrics metrics;
    /** Processing time of the last logged offer refusal; refusals are counted always, logged once a minute. */
    private transient long lastRefusalLogMs = Long.MIN_VALUE;

    /** Processing time captured in {@link #open}; a halt decided long before it is a replay, not a lag sample. */
    private transient long jobStartMs;

    /** A halt decided more than this before {@link #jobStartMs} records no {@code HaltPropagationMs} sample. */
    static final long STARTUP_REPLAY_SLACK_MS = 60_000L;

    static final long REFUSAL_LOG_INTERVAL_MS = 60_000L;

    /**
     * SDV {@code bounds.hpp} {@code kGateEntryRetentionMs}: the longest authorization lifetime (14 days) plus the
     * 5-minute skew clamp. A car prunes a HOLD watermark older than this, and no authorization it covers is valid.
     */
    static final long CAR_GATE_RETENTION_MS = 14L * 24 * 60 * 60 * 1000 + 5L * 60 * 1000;

    /**
     * Per campaign, the Merkle tree of each wave built from one {@link CampaignRow} object: transient operator memory,
     * not state (no codec change). A new row object (every refresh pass, or a restore) rebuilds on first use.
     */
    private transient Map<String, RowTrees> trees;
    /** Trees built since open; tests read it to check that offers of one row reuse the tree. */
    transient int treeBuilds;
    /** Control records acted on (past the backstop-copy skip) since open; tests read it (review p421 c1 W1). */
    transient int keyedPasses;

    private static final class RowTrees {
        final CampaignRow row;
        final Map<Integer, OtaMerkle.Tree> byWave = new HashMap<>();

        RowTrees(CampaignRow row) {
            this.row = row;
        }
    }

    public OtaSyncWaveFunction(double globalRatePerSecond, int burst) {
        if (!(globalRatePerSecond > 0) || Double.isInfinite(globalRatePerSecond)) {
            throw new IllegalArgumentException("ota.global.admissions.per.second must be positive and finite");
        }
        if (burst < 1) {
            throw new IllegalArgumentException("ota.admission.burst must be >= 1");
        }
        this.globalRatePerSecond = globalRatePerSecond;
        this.burst = burst;
    }

    @Override
    public void open(Configuration parameters) throws Exception {
        super.open(parameters);
        admission = getRuntimeContext().getState(ADMISSION);
        OtaMetrics flink = new OtaSyncMetrics.Flink(getRuntimeContext().getMetricGroup());
        metrics = observe(flink);
        org.apache.flink.api.common.functions.RuntimeContext rc = getRuntimeContext();
        jobStartMs = rc instanceof org.apache.flink.streaming.api.operators.StreamingRuntimeContext
                ? ((org.apache.flink.streaming.api.operators.StreamingRuntimeContext) rc).getProcessingTimeService()
                        .getCurrentProcessingTime()
                : System.currentTimeMillis();
    }

    /** The operator's metric sink; tests override it to observe what is recorded. */
    OtaMetrics observe(OtaMetrics flink) {
        return flink;
    }

    /** The wave's tree for {@code row}, built once per row object; throws as {@link OtaMerkle.Tree} does. */
    OtaMerkle.Tree treeFor(CampaignRow row, int wave) {
        if (trees == null) {
            trees = new HashMap<>();
        }
        RowTrees rt = trees.get(row.campaignId);
        if (rt == null || rt.row != row) {
            rt = new RowTrees(row);
            trees.put(row.campaignId, rt);
        }
        OtaMerkle.Tree t = rt.byWave.get(wave);
        if (t == null) {
            t = new OtaMerkle.Tree(row.waveVins.getOrDefault(wave, Collections.emptyList()));
            treeBuilds++;
            rt.byWave.put(wave, t);
        }
        return t;
    }

    /** The campaign rate capped by the global cap (D6). */
    double rateFor(CampaignRow row) {
        return row.ratePerSecond > 0 ? Math.min(row.ratePerSecond, globalRatePerSecond) : globalRatePerSecond;
    }

    @Override
    public void processElement(Candidate c, ReadOnlyContext ctx, Collector<OtaOfferSink.Publish> out)
            throws Exception {
        OtaMetrics prev = OtaSyncMetrics.bind(metrics);
        try {
            if (c.isCancel()) {
                // Security cycle 1 W1: a checkin CANCEL for every car in a cancelled campaign's assignment, admitted
                // or not, with the CampaignCancelled record's issuedAtMs; it admits nothing.
                OtaOfferSink.Publish p = tryPublish(c.vin,
                        () -> OtaOfferBuilder.cancel(c.campaignId, c.wave, c.vin, c.cancelIssuedAtMs()));
                if (p != null) {
                    out.collect(p);
                }
                return;
            }
            if (c.hold) {
                OtaOfferSink.Publish p = tryPublish(c.vin,
                        () -> OtaOfferBuilder.hold(c.campaignId, c.wave, c.vin, c.holdIssuedAtMs));
                if (p != null) {
                    out.collect(p);
                }
                return;
            }
            long now = ctx.currentProcessingTime();
            ReadOnlyBroadcastState<String, Control> control = ctx.getBroadcastState(OtaSyncVinFunction.CONTROL);
            CampaignRow row = ctx.getBroadcastState(OtaSyncVinFunction.CAMPAIGNS).get(c.campaignId);
            Control open = control.get(c.waveKey() + "#OPEN");
            Control halt = control.get(c.waveKey() + "#HALT");
            WaveAdmission adm = admission.value();
            if (control.get(c.campaignId + "#CANCEL") != null || (adm != null && adm.isCancelled())) {
                metrics.inc(OtaMetrics.REFUSED_WAVE_CLOSED);
                return; // a cancelled campaign admits nothing (fail closed)
            }
            if (row != null && !row.isRunning()) {
                metrics.inc(OtaMetrics.REFUSED_WAVE_CLOSED);
                return; // a HALTED (or no longer listed) campaign admits nothing; its row is kept for HOLDs only
            }
            if (adm == null) {
                boolean halted = halt != null && (open == null || open.issuedAtMs <= halt.holdIssuedAtMs);
                if (row == null || row.content == null || open == null || halted) {
                    metrics.inc(OtaMetrics.REFUSED_WAVE_CLOSED);
                    return;
                }
                adm = new WaveAdmission(c.campaignId, c.wave, rateFor(row), burst, row.waveSize(c.wave),
                        OtaSyncMetrics.BOUND);
                adm.onWaveOpened(open.issuedAtMs, now);
            }
            if (row == null || row.content == null || open == null) {
                // Nothing to offer until the row and authorization are known: admit nothing, spend no token.
                metrics.inc(OtaMetrics.REFUSED_WAVE_CLOSED);
                return;
            }
            WaveAdmission.Decision d = adm.offer(c.vin, now);
            admission.update(adm);
            if (d != WaveAdmission.Decision.ADMITTED && d != WaveAdmission.Decision.REOFFER) {
                return;
            }
            try {
                out.collect(publish(c.vin, OtaOfferBuilder.offer(row.content, c.wave, c.vin, treeFor(row, c.wave),
                        open.signedAuthorization, now, halt != null)));
            } catch (IllegalArgumentException refused) {
                // Fail closed: an offer that does not verify is never published. Counted on every refusal; logged
                // at most once a minute, since every checkin of every car in the wave repeats it.
                metrics.inc(OtaSyncMetrics.OFFER_REFUSED);
                if (lastRefusalLogMs == Long.MIN_VALUE || now - lastRefusalLogMs >= REFUSAL_LOG_INTERVAL_MS) {
                    lastRefusalLogMs = now;
                    LOG.warn("OTA offer refused campaign={} wave={}: {}", c.campaignId, c.wave,
                            refused.getMessage());
                }
            }
        } finally {
            OtaSyncMetrics.restore(prev);
        }
    }

    @Override
    public void processBroadcastElement(Broadcast b, Context ctx, Collector<OtaOfferSink.Publish> out)
            throws Exception {
        ReadOnlyBroadcastState<String, Control> before = ctx.getBroadcastState(OtaSyncVinFunction.CONTROL);
        Control c = b.control;
        Control openBefore = c == null ? null : before.get(OtaSyncRecords.waveKey(c.campaignId, c.wave) + "#OPEN");
        Control haltBefore = c == null ? null : before.get(OtaSyncRecords.waveKey(c.campaignId, c.wave) + "#HALT");
        Control sameKeyBefore = c == null ? null : before.get(c.key());
        OtaSyncVinFunction.applyBroadcast(b, ctx.getBroadcastState(OtaSyncVinFunction.CAMPAIGNS),
                ctx.getBroadcastState(OtaSyncVinFunction.CONTROL));
        if (c == null) {
            return;
        }
        if (b.backstop && sameKeyBefore != null && c.latestTime() <= sameKeyBefore.latestTime()) {
            // A campaigns-table copy of a record already applied (every refresh repeats it): nothing to do, and no
            // pass over keyed state (review p421 c1 W1).
            return;
        }
        keyedPasses++;
        long now = ctx.currentProcessingTime();
        String key = OtaSyncRecords.waveKey(c.campaignId, c.wave);
        OtaMetrics prev = OtaSyncMetrics.bind(metrics);
        try {
            if (Control.WAVE_HALTED.equals(c.type)) {
                if (openBefore != null && openBefore.issuedAtMs > c.holdIssuedAtMs) {
                    return; // superseded by a newer WaveOpened (D30, arrived out of order)
                }
                // The same halt as the stored one (a replay from the compacted topic after a restore) was already
                // applied: no revocation HOLDs again. A strictly older halt arriving after a newer one still revokes
                // the cars admitted after its decidedAt (with the newer hold time, WaveAdmission#halt) but records no
                // propagation sample; nor does a halt decided long before this job started (a stateless replay).
                boolean sameHalt = haltBefore != null && c.holdIssuedAtMs == haltBefore.holdIssuedAtMs
                        && c.decidedAtMs == haltBefore.decidedAtMs;
                boolean newerHalt = haltBefore == null || c.holdIssuedAtMs > haltBefore.holdIssuedAtMs;
                boolean sample = newerHalt && c.decidedAtMs >= jobStartMs - STARTUP_REPLAY_SLACK_MS;
                boolean[] applied = {false};
                java.util.Set<String> held = new java.util.HashSet<>();
                if (!sameHalt) {
                    ctx.applyToKeyedState(ADMISSION, (k, state) -> {
                        WaveAdmission adm = state.value();
                        if (key.equals(k) && adm != null) {
                            // applyToKeyedState visits local keys only: this is the key-owning subtask.
                            for (OtaOfferSink.Publish p : revocationHolds(adm, c, now, sample)) {
                                out.collect(p);
                                held.add(OtaSyncRecords.vinFor(p.thingName));
                            }
                            state.update(adm);
                            applied[0] = true;
                        }
                    });
                }
                // Without an admission, only the key-owning subtask records (the record reaches every subtask).
                if (!applied[0] && sample && ownsKey(key)) {
                    metrics.record(OtaMetrics.HALT_PROPAGATION_MS, now - c.decidedAtMs);
                }
                // The record is broadcast to every subtask: only the one owning the wave's key sends holdVins HOLDs.
                // A halt older than the car's gate retention is one the car has pruned (and its authorizations have
                // expired): its replay after a stateless start pushes nothing (security p421 c1 S3).
                if (ownsKey(key) && now - c.holdIssuedAtMs <= CAR_GATE_RETENTION_MS) {
                    for (OtaOfferSink.Publish p : holdVinsHolds(c, haltBefore, held)) {
                        out.collect(p);
                    }
                }
            } else if (Control.CAMPAIGN_CANCELLED.equals(c.type)) {
                if (c.issuedAtMs <= 0) {
                    // parseControl refuses this; refuse again before any admission is marked cancelled, so a later
                    // valid record still sends every CANCEL.
                    metrics.inc(OtaSyncMetrics.PUBLISH_BUILD_FAILED);
                    return;
                }
                ctx.applyToKeyedState(ADMISSION, (k, state) -> {
                    WaveAdmission adm = state.value();
                    if (adm != null && c.campaignId.equals(adm.campaignId)) {
                        for (OtaOfferSink.Publish p : cancelOffers(adm, c)) {
                            out.collect(p);
                        }
                        state.update(adm);
                    }
                });
            } else if (Control.WAVE_OPENED.equals(c.type)) {
                ctx.applyToKeyedState(ADMISSION, (k, state) -> {
                    WaveAdmission adm = state.value();
                    if (key.equals(k) && adm != null) {
                        adm.onWaveOpened(c.issuedAtMs, now);
                        state.update(adm);
                    }
                });
            }
        } finally {
            OtaSyncMetrics.restore(prev);
        }
    }

    /**
     * Applies {@code halt} to {@code adm} at processing time {@code nowMs} and returns one revocation {@code HOLD}
     * per car admitted after the halt's {@code decidedAt}; each carries the halt's {@code holdIssuedAtMs} (D30), never
     * {@code nowMs}. {@link WaveAdmission#halt} records {@link OtaMetrics#HALT_PROPAGATION_MS}.
     */
    static List<OtaOfferSink.Publish> revocationHolds(WaveAdmission adm, Control halt, long nowMs) {
        return revocationHolds(adm, halt, nowMs, true);
    }

    /** As {@link #revocationHolds(WaveAdmission, Control, long)}; records the propagation sample only if asked. */
    static List<OtaOfferSink.Publish> revocationHolds(WaveAdmission adm, Control halt, long nowMs,
            boolean recordPropagation) {
        List<OtaOfferSink.Publish> out = new ArrayList<>();
        for (WaveAdmission.Revocation r : adm.halt(halt.decidedAtMs, halt.holdIssuedAtMs, nowMs,
                recordPropagation)) {
            add(out, tryPublish(r.vin, () -> OtaOfferBuilder.hold(adm.campaignId, adm.wave, r.vin, r.holdIssuedAtMs)));
        }
        return out;
    }

    /**
     * Applies {@code cancel} (a {@code CampaignCancelled} record) to {@code adm} and returns one {@code CANCEL} per
     * admitted car, each with the record's {@code issuedAtMs}. A replay returns nothing ({@link WaveAdmission#cancel}).
     */
    static List<OtaOfferSink.Publish> cancelOffers(WaveAdmission adm, Control cancel) {
        List<OtaOfferSink.Publish> out = new ArrayList<>();
        for (String vin : adm.cancel()) {
            add(out, tryPublish(vin, () -> OtaOfferBuilder.cancel(adm.campaignId, adm.wave, vin, cancel.issuedAtMs)));
        }
        return out;
    }

    /**
     * {@code HOLD}s for the {@code WaveHalted} record's {@code holdVins}, each with the halt's {@code holdIssuedAtMs},
     * whether or not this job has an admission for the car. Skips VINs in {@code alreadyHeld} (revoked by this halt).
     * {@code haltBefore} is the stored halt for the key before this record: a newer one sends nothing; the same halt
     * sends only the VINs it did not list (a replay sends nothing new, while the topic record arriving after its
     * campaigns-table copy, which lists none, still sends every one, prompt 421).
     */
    static List<OtaOfferSink.Publish> holdVinsHolds(Control halt, Control haltBefore,
            java.util.Set<String> alreadyHeld) {
        List<OtaOfferSink.Publish> out = new ArrayList<>();
        if (haltBefore != null && haltBefore.holdIssuedAtMs > halt.holdIssuedAtMs) {
            return out;
        }
        java.util.Set<String> sent = haltBefore != null && haltBefore.holdIssuedAtMs == halt.holdIssuedAtMs
                ? new java.util.HashSet<>(haltBefore.holdVins) : java.util.Collections.<String>emptySet();
        for (String vin : new java.util.LinkedHashSet<>(halt.holdVins)) {
            if (!alreadyHeld.contains(vin) && !sent.contains(vin)) {
                add(out, tryPublish(vin,
                        () -> OtaOfferBuilder.hold(halt.campaignId, halt.wave, vin, halt.holdIssuedAtMs)));
            }
        }
        return out;
    }

    /** True when this subtask owns keyed state for {@code key}. */
    private boolean ownsKey(String key) {
        org.apache.flink.api.common.functions.RuntimeContext rc = getRuntimeContext();
        return org.apache.flink.runtime.state.KeyGroupRangeAssignment.assignKeyToParallelOperator(key,
                rc.getMaxNumberOfParallelSubtasks(), rc.getNumberOfParallelSubtasks())
                == rc.getIndexOfThisSubtask();
    }

    /** Builds one {@code Publish}; returns the payload builder's result or null. */
    private interface Payload {
        byte[] build();
    }

    /**
     * Builds the {@code Publish} for one car, or returns null (counted as {@link OtaSyncMetrics#PUBLISH_BUILD_FAILED})
     * when its payload or topic refuses: one malformed VIN or record must not throw out of the operator, which would
     * crash-loop the job on replay and stop every other car's HOLD and CANCEL.
     */
    static OtaOfferSink.Publish tryPublish(String vin, Payload payload) {
        try {
            OtaOfferSink.topicFor(OtaSyncRecords.thingNameFor(vin));
            return publish(vin, payload.build());
        } catch (IllegalArgumentException refused) {
            OtaSyncMetrics.BOUND.inc(OtaSyncMetrics.PUBLISH_BUILD_FAILED);
            LOG.warn("OTA publish not built vin={}: {}", vin, refused.getMessage());
            return null;
        }
    }

    private static void add(List<OtaOfferSink.Publish> out, OtaOfferSink.Publish p) {
        if (p != null) {
            out.add(p);
        }
    }

    private static OtaOfferSink.Publish publish(String vin, byte[] payload) {
        return new OtaOfferSink.Publish(OtaSyncRecords.thingNameFor(vin), payload);
    }
}
