// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.io.Serializable;
import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Per-wave admission, keyed by {@code (campaignId, wave)} (spec D6, D7, S9): a token bucket at the campaign rate and
 * an admitted set {@code VIN -> admittedAtMs}.
 *
 * <ul>
 *   <li>A car already admitted is re-offered without spending a token, keeping its first admission time.</li>
 *   <li>A new car is admitted only if the wave is OPEN, a token is available and the admitted count is below the wave
 *       size.</li>
 *   <li>After {@link #halt(long, long, long)} is processed nothing more is admitted (the wave refuses with
 *       {@link Decision#REFUSED_WAVE_CLOSED}), and cars admitted after the halt's {@code decidedAt} but before the
 *       halt arrived are revoked with an immediate HOLD (S9 as restated by D30).</li>
 *   <li>A {@code WaveOpened} newer than the halt ({@link #onWaveOpened(long, long)}) clears it and admission
 *       reopens.</li>
 * </ul>
 *
 * Every decision counts its metric ({@link OtaMetrics}). T5.4 keeps this object's fields in Flink keyed state.
 */
@org.apache.flink.api.common.typeinfo.TypeInfo(OtaTypes.Factory.class)
public final class WaveAdmission implements Serializable {

    private static final long serialVersionUID = 1L;

    /** Outcome of offering one car to the wave. */
    public enum Decision {
        /** Newly admitted; a token was spent. Metric {@link OtaMetrics#ADMITTED_PER_SECOND}. */
        ADMITTED(OtaMetrics.ADMITTED_PER_SECOND),
        /** Already in the admitted set; re-offered without a token. Counts no refusal. */
        REOFFER(null),
        /** No token available. Metric {@link OtaMetrics#REFUSED_RATE}. */
        REFUSED_RATE(OtaMetrics.REFUSED_RATE),
        /** Wave halted, cancelled, not yet open, or full. Metric {@link OtaMetrics#REFUSED_WAVE_CLOSED}. */
        REFUSED_WAVE_CLOSED(OtaMetrics.REFUSED_WAVE_CLOSED);

        /** Metric this decision counts, or null for none. */
        public final String metric;

        Decision(String metric) {
            this.metric = metric;
        }
    }

    // Package-private data fields: OtaCodecs.WaveAdmissionCodec writes every one of them (R-C2). The metric sink is
    // behaviour: the codec re-attaches OtaSyncMetrics.BOUND, the stateless forwarder every keyed instance uses.
    final String campaignId;
    final int wave;

    final double ratePerSecond;
    final int burst;
    final int waveSize;
    private final OtaMetrics metrics;

    /** VIN -> first admission time, in admission order. */
    final LinkedHashMap<String, Long> admitted = new LinkedHashMap<>();

    boolean open;
    boolean halted;
    /** Set by {@link #cancel}; a cancelled wave never admits or reopens. */
    boolean cancelled;
    /** The latest processed halt's {@code holdIssuedAtMs}; meaningful only while {@link #halted}. */
    long haltHoldIssuedAtMs = Long.MIN_VALUE;

    double tokens;
    long lastRefillMs;

    /**
     * @param campaignId     campaign id
     * @param wave           wave number
     * @param ratePerSecond  token refill rate (campaign rate, capped by the global cap; default 20/s, D6)
     * @param burst          bucket capacity
     * @param waveSize       maximum admitted cars in this wave
     * @param metrics        metric sink
     */
    public WaveAdmission(String campaignId, int wave, double ratePerSecond, int burst, int waveSize, OtaMetrics metrics) {
        if (campaignId == null || campaignId.isEmpty()) {
            throw new IllegalArgumentException("campaignId is empty");
        }
        if (!(ratePerSecond > 0) || Double.isInfinite(ratePerSecond)) {
            throw new IllegalArgumentException("ratePerSecond must be positive and finite");
        }
        if (burst < 1) {
            throw new IllegalArgumentException("burst must be >= 1");
        }
        if (waveSize < 0) {
            throw new IllegalArgumentException("waveSize must be >= 0");
        }
        if (metrics == null) {
            throw new IllegalArgumentException("metrics is null");
        }
        this.campaignId = campaignId;
        this.wave = wave;
        this.ratePerSecond = ratePerSecond;
        this.burst = burst;
        this.waveSize = waveSize;
        this.metrics = metrics;
    }

    /** Opens the wave for admission at {@code nowMs}. A halted wave stays halted (only a newer WaveOpened clears it). */
    public void open(long nowMs) {
        if (cancelled || halted || open) {
            return;
        }
        startBucket(nowMs);
        open = true;
    }

    /**
     * Processes a {@code WaveOpened} record whose authorization has {@code authorizationIssuedAtMs}, at processing
     * time {@code nowMs}. If the wave is halted and the authorization is strictly later than the halt's
     * {@code holdIssuedAtMs}, the halt is cleared and the wave reopens for admission (token bucket restarted at
     * {@code nowMs}); an older or equal authorization changes nothing (D30, cycle 2 review W3, R-C3 latest wins). On a
     * wave that is not halted it opens the wave as {@link #open(long)} does.
     */
    public void onWaveOpened(long authorizationIssuedAtMs, long nowMs) {
        if (cancelled) {
            return;
        }
        if (halted) {
            if (authorizationIssuedAtMs <= haltHoldIssuedAtMs) {
                return;
            }
            halted = false;
            startBucket(nowMs);
            open = true;
            return;
        }
        open(nowMs);
    }

    /** A car revoked by a late halt: emit an immediate {@code HOLD} with {@code issuedAtMs = holdIssuedAtMs}. */
    public static final class Revocation implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String vin;
        /** The halt's {@code holdIssuedAtMs} from the {@code WaveHalted} record (D30). */
        public final long holdIssuedAtMs;

        public Revocation(String vin, long holdIssuedAtMs) {
            this.vin = vin;
            this.holdIssuedAtMs = holdIssuedAtMs;
        }
    }

    /** Offers {@code vin} at {@code nowMs}; counts the decision's metric. */
    public Decision offer(String vin, long nowMs) {
        return count(decide(vin, nowMs));
    }

    private Decision decide(String vin, long nowMs) {
        if (cancelled || halted || !open) {
            return Decision.REFUSED_WAVE_CLOSED;
        }
        if (admitted.containsKey(vin)) {
            return Decision.REOFFER;
        }
        if (admitted.size() >= waveSize) {
            return Decision.REFUSED_WAVE_CLOSED;
        }
        refill(nowMs);
        if (tokens < 1.0) {
            return Decision.REFUSED_RATE;
        }
        tokens -= 1.0;
        admitted.put(vin, nowMs);
        return Decision.ADMITTED;
    }

    private Decision count(Decision d) {
        if (d.metric != null) {
            metrics.inc(d.metric);
        }
        return d;
    }

    /**
     * Processes a {@code WaveHalted} record from {@code ota-control} decided at {@code decidedAtMs}, carrying
     * {@code holdIssuedAtMs}, and arriving at processing time {@code arrivedAtMs} (S9 as restated by D30). The wave admits nothing afterwards; every car whose
     * admission time is later than {@code decidedAtMs} (admitted inside the {@code ota-control} lag) is revoked: it is
     * returned (with the halt's {@code holdIssuedAtMs}) so the caller emits an immediate {@code HOLD}, and counted as {@link OtaMetrics#HOLD_REVOKED}. Cars
     * admitted at or before {@code decidedAtMs} are not returned; they get {@code HOLD} at their next checkin (D27 W1).
     * Records {@link OtaMetrics#HALT_PROPAGATION_MS} = {@code arrivedAtMs - decidedAtMs}.
     *
     * @return cars to revoke with an immediate HOLD, in admission order
     */
    public List<Revocation> halt(long decidedAtMs, long holdIssuedAtMs, long arrivedAtMs) {
        return halt(decidedAtMs, holdIssuedAtMs, arrivedAtMs, true);
    }

    /**
     * As {@link #halt(long, long, long)}, recording {@link OtaMetrics#HALT_PROPAGATION_MS} only when
     * {@code recordPropagation}. Revocations carry the larger of this halt's and any earlier processed halt's
     * {@code holdIssuedAtMs}, so an older halt arriving after a newer one revokes with the newer hold time.
     */
    public List<Revocation> halt(long decidedAtMs, long holdIssuedAtMs, long arrivedAtMs,
            boolean recordPropagation) {
        // Close first: whatever follows, nothing more is admitted.
        open = false;
        haltHoldIssuedAtMs = halted ? Math.max(haltHoldIssuedAtMs, holdIssuedAtMs) : holdIssuedAtMs;
        halted = true;
        if (recordPropagation) {
            metrics.record(OtaMetrics.HALT_PROPAGATION_MS, arrivedAtMs - decidedAtMs);
        }
        List<Revocation> out = new ArrayList<>();
        for (Map.Entry<String, Long> e : admitted.entrySet()) {
            if (e.getValue() > decidedAtMs) {
                out.add(new Revocation(e.getKey(), haltHoldIssuedAtMs));
                metrics.inc(OtaMetrics.HOLD_REVOKED);
            }
        }
        return out;
    }

    /** Admission time of {@code vin}, or null if it was never admitted. */
    public Long admittedAt(String vin) {
        return admitted.get(vin);
    }

    /**
     * Processes a {@code CampaignCancelled} record: the wave closes for good (nothing is admitted or reopened
     * afterwards) and the first call returns every admitted VIN, in admission order, so the caller sends each a
     * {@code CANCEL}. Any later call (a replay) returns nothing.
     */
    public List<String> cancel() {
        open = false;
        if (cancelled) {
            return Collections.emptyList();
        }
        cancelled = true;
        return new ArrayList<>(admitted.keySet());
    }

    /** True once {@link #cancel} was processed. */
    public boolean isCancelled() {
        return cancelled;
    }

    /**
     * The {@code offerId} for {@code vin} in this wave, used by the offer, every re-offer and a revocation {@code HOLD}:
     * {@link OtaOfferIds#of} over {@code (campaignId, wave, vin)} (D31).
     */
    public String offerIdFor(String vin) {
        return OtaOfferIds.of(campaignId, wave, vin);
    }

    /** Read-only view of the admitted set. */
    public Map<String, Long> admitted() {
        return Collections.unmodifiableMap(admitted);
    }

    private void startBucket(long nowMs) {
        tokens = burst;
        lastRefillMs = nowMs;
    }

    private void refill(long nowMs) {
        if (nowMs > lastRefillMs) {
            tokens = Math.min(burst, tokens + (nowMs - lastRefillMs) * ratePerSecond / 1000.0);
            lastRefillMs = nowMs;
        }
    }
}
