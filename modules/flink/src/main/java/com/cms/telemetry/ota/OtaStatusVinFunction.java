// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.util.HashMap;

import org.apache.flink.api.common.state.ValueState;
import org.apache.flink.api.common.state.ValueStateDescriptor;
import org.apache.flink.api.common.typeinfo.TypeInformation;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.configuration.Configuration;
import org.apache.flink.streaming.api.functions.KeyedProcessFunction;
import org.apache.flink.util.Collector;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import com.cms.telemetry.ota.OtaStatusProcessor.SeqDecision;
import com.cms.telemetry.ota.OtaStatusProcessor.VinStatusStage;
import com.cms.telemetry.ota.OtaStatusRecords.StatusEvent;
import com.cms.telemetry.ota.OtaStatusRecords.VinInput;
import com.cms.telemetry.ota.OtaStatusRecords.WaveInput;

import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;

/**
 * VIN-keyed stage of the OTA status app wrapping {@link VinStatusStage}. On {@link SeqDecision#APPLY} it writes
 * {@code ota-vehicle-status} (conditional on {@code seq}) and forwards the car state to the wave stage; a critical
 * event is forwarded to every wave the car has reported a status in.
 */
public class OtaStatusVinFunction extends KeyedProcessFunction<String, VinInput, WaveInput> {

    private static final long serialVersionUID = 1L;
    private static final Logger LOG = LoggerFactory.getLogger(OtaStatusVinFunction.class);

    static final ValueStateDescriptor<VinStatusStage> STAGE = new ValueStateDescriptor<>("vin-stage",
            TypeInformation.of(VinStatusStage.class));
    /** offerId -> {@code <campaignId>#<wave>} of every offer this car reported on. */
    @SuppressWarnings({"unchecked", "rawtypes"})
    static final ValueStateDescriptor<HashMap<String, WaveInput>> OFFERS = new ValueStateDescriptor<>("vin-offers",
            (TypeInformation) Types.MAP(Types.STRING, TypeInformation.of(WaveInput.class)));

    private final String vehicleStatusTable;
    private final String region;
    private final int maxWave;
    private final OtaStatusMembership.Loader membershipLoader;

    private transient ValueState<VinStatusStage> stage;
    private transient ValueState<HashMap<String, WaveInput>> offers;
    private transient DynamoDbClient ddb;
    private transient OtaStatusMembership.Cache membership;
    private transient OtaMetrics metrics;

    /** No membership source: no car is a member of any wave, so every status is dropped (fail closed). */
    public OtaStatusVinFunction(String vehicleStatusTable, String region, int maxWave) {
        this(vehicleStatusTable, region, maxWave, OtaStatusMembership.NO_MEMBERS);
    }

    /**
     * As above with wave membership from {@code membershipLoader}: a status whose VIN is not a signed member of the
     * wave its offer names is dropped and counted ({@link OtaStatusProcessor#METRIC_STATUS_NOT_MEMBER}) before the
     * {@code ota-vehicle-status} write and before the wave stage.
     */
    public OtaStatusVinFunction(String vehicleStatusTable, String region, int maxWave,
            OtaStatusMembership.Loader membershipLoader) {
        if (vehicleStatusTable == null || vehicleStatusTable.isEmpty()) {
            throw new IllegalArgumentException("ota.vehicle.status.table is empty");
        }
        if (maxWave < 0) {
            throw new IllegalArgumentException("ota.status.max.wave must be >= 0");
        }
        this.vehicleStatusTable = vehicleStatusTable;
        this.region = region;
        this.maxWave = maxWave;
        if (membershipLoader == null) {
            throw new IllegalArgumentException("membership loader is required");
        }
        this.membershipLoader = membershipLoader;
    }

    @Override
    public void open(Configuration parameters) throws Exception {
        super.open(parameters);
        stage = getRuntimeContext().getState(STAGE);
        offers = getRuntimeContext().getState(OFFERS);
        membershipLoader.open();
        membership = new OtaStatusMembership.Cache(membershipLoader);
        metrics = new OtaSyncMetrics.Flink(getRuntimeContext().getMetricGroup());
        ddb = DynamoDbClient.builder().region(Region.of(region)).build();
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
    public void processElement(VinInput in, Context ctx, Collector<WaveInput> out) throws Exception {
        HashMap<String, WaveInput> known = offers.value();
        if (in.status == null) {
            if (known != null) {
                for (WaveInput w : known.values()) {
                    out.collect(new WaveInput(w.campaignId, w.wave, in.vin, null, in.openedAtCarMs,
                            in.openedAtCarMs, in.episodeKey));
                }
            }
            return;
        }
        StatusEvent ev = in.status;
        // Bounded car-supplied ids (security cycle 1 W3), also when a record skipped toStatusEvent: before any state.
        if (!OtaStatusRecords.validCampaignId(ev.campaignId) || !OtaStatusRecords.validOfferId(ev.offerId)) {
            metrics.inc(OtaMetrics.STATUS_MALFORMED);
            return;
        }
        VinStatusStage s = stage.value();
        if (s == null) {
            s = new VinStatusStage();
        }
        com.meridian.ota.v1.OtaStatus proto = ev.toProto();
        if (s.decide(proto) != SeqDecision.APPLY) {
            return;
        }
        WaveInput prior = known == null ? null : known.get(ev.offerId);
        int wave = prior != null ? prior.wave : OtaStatusRecords.resolveWave(ev.campaignId, ev.vin, ev.offerId, maxWave);
        long now = ctx.timerService().currentProcessingTime();
        // Membership comes from the wave's signed assignment, never from the status (security cycle 1, 5S T1). A
        // non-member (also any wave < 0) leaves no trace: no seq, no offer, no ota-vehicle-status row, nothing for the
        // wave stage.
        OtaStatusMembership.Members members = membership.membersFor(ev.campaignId, wave, ev.vin, now);
        if (members == null) {
            metrics.inc(OtaStatusProcessor.METRIC_STATUS_NOT_MEMBER);
            LOG.warn("OTA status from a non-member campaign=[{}] wave={} offer=[{}]",
                    OtaStatusRecords.redact(ev.campaignId), wave, OtaStatusRecords.redact(ev.offerId));
            return;
        }
        // The write comes first: a status DynamoDB refuses as invalid (a poison record) is counted and dropped, never
        // thrown, so it cannot crash-loop the job. Retryable errors are retried, then thrown (replayed after restart).
        try {
            apply(ddb, vehicleStatusTable, ev, wave, members, now, metrics);
        } catch (RuntimeException e) {
            if (!OtaStatusRecords.isValidation(e)) {
                throw e;
            }
            metrics.inc(OtaStatusRecords.STATUS_WRITE_REJECTED);
            LOG.warn("OTA status rejected by ota-vehicle-status campaign=[{}] offer=[{}]",
                    OtaStatusRecords.redact(ev.campaignId), OtaStatusRecords.redact(ev.offerId));
            return;
        }
        s.onStatus(proto);
        stage.update(s);
        if (prior == null) {
            if (known == null) {
                known = new HashMap<>();
            }
            known.put(ev.offerId, new WaveInput(ev.campaignId, wave, ev.vin, null, 0L));
            offers.update(known);
        }
        long stateAt = stateTimeOf(ctx.timestamp(), now);
        out.collect(new WaveInput(ev.campaignId, wave, ev.vin, ev.state, stateAt, carTimeOf(ev, stateAt), null));
    }

    /**
     * The wave stage's state time for a status: the record's Kafka timestamp (ingest time, so downtime of this app
     * does not look like silence from the car), capped at processing time {@code nowMs}. A record without a timestamp
     * (null, or Kafka's -1) falls back to {@code nowMs}.
     */
    static long stateTimeOf(Long recordTimestamp, long nowMs) {
        if (recordTimestamp == null || recordTimestamp <= 0) {
            return nowMs;
        }
        return Math.min(recordTimestamp, nowMs);
    }

    /** Largest difference between a status's car time and its ingest time for the car time to be trusted. */
    static final long MAX_CAR_CLOCK_SKEW_MS = 5 * 60_000L;

    /**
     * The status's car time, or 0 (unknown) when it is unset, the car reports its clock unsynchronised, or it differs
     * from the record's ingest time {@code ingestMs} by more than {@link #MAX_CAR_CLOCK_SKEW_MS} (a wrong car clock;
     * an unknown install car time counts its episodes, fail closed).
     */
    static long carTimeOf(StatusEvent ev, long ingestMs) {
        if (ev.carTimeMs <= 0 || com.meridian.ota.v1.ReasonCode.REASON_CODE_NOT_SYNCHRONISED.name().equals(ev.reasonCode)) {
            return 0L;
        }
        if (Math.abs(ev.carTimeMs - ingestMs) > MAX_CAR_CLOCK_SKEW_MS) {
            return 0L;
        }
        return ev.carTimeMs;
    }

    /** The write done on APPLY; static so OtaStatusVehicleWriteTest exercises exactly this path. */
    static boolean apply(DynamoDbClient ddb, String table, StatusEvent ev, int wave, long nowMs) {
        return OtaStatusRecords.writeVehicleStatus(ddb, table, ev, wave, nowMs);
    }

    /**
     * As above with the campaign's links from {@code members} (the wave the VIN is a signed member of, D-223c). The
     * status supplies only which campaign row; the link values never come from it.
     */
    static boolean apply(DynamoDbClient ddb, String table, StatusEvent ev, int wave,
            OtaStatusMembership.Members members, long nowMs, OtaMetrics metrics) {
        return OtaStatusRecords.writeVehicleStatus(ddb, table, ev, wave, members, nowMs, metrics);
    }
}
