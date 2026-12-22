// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.io.Serializable;
import java.util.Collections;
import java.util.List;
import java.util.Map;

import org.apache.flink.api.common.eventtime.WatermarkStrategy;
import org.apache.flink.api.common.functions.FlatMapFunction;
import org.apache.flink.api.common.serialization.SimpleStringSchema;
import org.apache.flink.api.java.functions.KeySelector;
import org.apache.flink.api.java.utils.ParameterTool;
import org.apache.flink.connector.kafka.source.KafkaSource;
import org.apache.flink.connector.kafka.source.reader.deserializer.KafkaRecordDeserializationSchema;
import org.apache.flink.streaming.api.datastream.DataStream;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.apache.flink.util.Collector;

/**
 * OTA sync app (SDV OTA v1a spec D5, D6, D7, D8, "Flink apps"). Reads {@code fw-checkin}, {@code ota-inventory} and
 * {@code ota-control} (broadcast); a VIN-keyed stage decides per car whether a RUNNING campaign's offer applies, then
 * a {@code (campaignId, wave)}-keyed stage ({@link WaveAdmission}) admits and publishes {@code OtaOffer}.
 */
public final class OtaSyncProcessor {

    /** A checkin older than this (against processing time) is ignored, as CampaignSyncProcessor does. */
    public static final long CHECKIN_FRESHNESS_MS = 30_000L;

    /** Default LKS freshness limit for install-rule signals, by {@code carTimeMs} (D8). */
    public static final long DEFAULT_SIGNAL_FRESHNESS_MS = 600_000L;

    /**
     * LKS {@code SIGNAL#} ids of the five install rules (cms-integration.md row 4a; built-in {@code vehicle-status}
     * template).
     */
    public static final List<Integer> INSTALL_RULE_SIGNAL_IDS = Collections.unmodifiableList(
            java.util.Arrays.asList(66, 60, 283, 210, 276));

    private OtaSyncProcessor() {
    }

    /** Job name shown by Managed Flink. */
    public static final String JOB_NAME = "CMS OTA Sync";

    /**
     * Entry point, reached through UniversalProcessor with {@code PROCESSOR_TYPE=OtaSyncProcessor}. Reads
     * {@code consumer.config.0} on Managed Flink, the arguments locally ({@link OtaJobParams}).
     */
    public static void main(String[] args) throws Exception {
        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        buildJob(env, OtaJobParams.load(args, env));
        env.execute(JOB_NAME);
    }

    /** Default backstop refresh of RUNNING {@code ota-campaigns} rows (spec "Flink apps" item 1). */
    public static final long DEFAULT_CAMPAIGN_REFRESH_MS = 30_000L;

    /**
     * Where the {@code ota-inventory} and {@code ota-control} sources start when there is no snapshot: the earliest
     * retained offset (prompt 421). Not the consumer group's committed offset: the group has committed past every
     * record, so a stateless job would never see a wave's {@code WaveOpened}, {@code WaveHalted} or the campaign's
     * {@code CampaignCancelled} again. A restore ignores this (the snapshot carries each split's offset).
     */
    static org.apache.flink.connector.kafka.source.enumerator.initializer.OffsetsInitializer statelessStart() {
        return org.apache.flink.connector.kafka.source.enumerator.initializer.OffsetsInitializer.earliest();
    }

    /** The {@code ota-inventory} source ({@link #statelessStart}). */
    static KafkaSource<OtaSyncRecords.CarEvent> inventorySource(ParameterTool params, String bootstrap, String groupId,
            java.util.Properties props) {
        return KafkaSource.<OtaSyncRecords.CarEvent>builder()
                .setBootstrapServers(bootstrap).setTopics(params.get("inventory.topic", "ota-inventory"))
                .setGroupId(groupId + "-inventory").setStartingOffsets(statelessStart())
                .setDeserializer(new InventoryDeserializer()).setProperties(props).build();
    }

    /** The {@code ota-control} source ({@link #statelessStart}). */
    static KafkaSource<String> controlSource(ParameterTool params, String bootstrap, String groupId,
            java.util.Properties props) {
        return KafkaSource.<String>builder()
                .setBootstrapServers(bootstrap).setTopics(params.get("control.topic", "ota-control"))
                .setGroupId(groupId + "-control").setStartingOffsets(statelessStart())
                .setValueOnlyDeserializer(new SimpleStringSchema()).setProperties(props).build();
    }

    /**
     * Operator uids in StreamGraph order. Pinned by OtaSyncUidTest: changing one breaks savepoint restore (R4).
     */
    public static final List<String> OPERATOR_UIDS = Collections.unmodifiableList(java.util.Arrays.asList(
            "ota-sync-checkin-source", "ota-sync-checkin-parser", "ota-sync-inventory-source",
            "ota-sync-control-source", "ota-sync-control-parser", "ota-sync-cohort-reload",
            "ota-sync-campaign-refresh",
            "ota-sync-vin-stage", "ota-sync-wave-admission", "ota-sync-offer-publisher"));

    /**
     * Builds the job exactly as main() will (T5.4). Parameters (default in brackets):
     * <ul>
     *   <li>{@code bootstrap.servers}, {@code group.id} [{@code ota-sync-processor}]: MSK, with IAM auth
     *       ({@code security.protocol}, {@code sasl.*} as CampaignSyncProcessor); each source uses
     *       {@code <group.id>-<source>}.</li>
     *   <li>{@code checkin.topic} [{@code fw-checkin}], {@code inventory.topic} [{@code ota-inventory}],
     *       {@code control.topic} [{@code ota-control}]. A restore resumes every source at its snapshot offsets.
     *       Without a snapshot, checkins start at latest and inventory and control at earliest (prompt 421;
     *       {@link #statelessStart}): {@code ota-control} is compacted with one key per record kind and wave, so its
     *       replay rebuilds every open, halt and cancel; {@code ota-inventory} keeps 7 days, so it rebuilds each
     *       car's latest inventory from that window. The campaign refresh also derives opens, halts and cancels
     *       from {@code ota-campaigns} rows ({@link OtaSyncCampaignSource}), so a lost control record is rebuilt
     *       within one refresh.</li>
     *   <li>{@code ota.campaigns.table} (required), {@code ota.assignments.bucket} [""; the refresh source refuses to
     *       open without it],
     *       {@code ota.campaigns.refresh.ms} [30000].</li>
     *   <li>{@code lks.vehicle.state.table} (required), {@code ota.signals.cache.ms} [5000]: how long a car's
     *       {@code SIGNAL#} read is reused; {@code ota.signal.freshness.ms} [600000] when the row sets none.</li>
     *   <li>{@code vehicles.table} [""]: vehicle registry ({@code cms-<stage>-storage-vehicles}, pk {@code vehicleId}
     *       = VIN) read for {@code timeZone}; empty means no time zone, so install-window campaigns refuse (D8).
     *       {@code ota.vehicle.status.table} [""]: {@code cms-<stage>-storage-ota-vehicle-status}, read for terminal
     *       states; empty means none known. Both are cached like {@code SIGNAL#} reads.</li>
     *   <li>{@code ota.global.admissions.per.second} [20] caps every campaign's rate (D6);
     *       {@code ota.admission.burst} [20] is the per-wave bucket capacity.</li>
     *   <li>The artifact host comes only from each campaign row's {@code manifestUrlHost} (stored by the OTA API from
     *       the release); there is no job-level fallback, and a row without one admits nothing.</li>
     *   <li>{@code iot.endpoint} (required), {@code aws.region} [{@code us-west-2}].</li>
     * </ul>
     */
    public static void buildJob(StreamExecutionEnvironment env, ParameterTool params) {
        String bootstrap = params.get("bootstrap.servers", "localhost:9092");
        String groupId = params.get("group.id", "ota-sync-processor");
        String region = params.get("aws.region", "us-west-2");
        env.getConfig().disableGenericTypes(); // R-C2: no Kryo anywhere in this job
        env.getConfig().disableAutoGeneratedUIDs(); // R-C2: every operator carries an explicit uid()
        java.util.Properties kafkaProps = new java.util.Properties();
        kafkaProps.setProperty("bootstrap.servers", bootstrap);
        kafkaProps.setProperty("security.protocol", params.get("security.protocol", "SASL_SSL"));
        kafkaProps.setProperty("sasl.mechanism", params.get("sasl.mechanism", "AWS_MSK_IAM"));
        kafkaProps.setProperty("sasl.jaas.config",
                params.get("sasl.jaas.config", "software.amazon.msk.auth.iam.IAMLoginModule required;"));
        kafkaProps.setProperty("sasl.client.callback.handler.class",
                params.get("sasl.client.callback.handler.class",
                        "software.amazon.msk.auth.iam.IAMClientCallbackHandler"));
        java.util.Properties props = com.cms.telemetry.KafkaConfig.withReconnect(kafkaProps);

        KafkaSource<String> checkinSource = KafkaSource.<String>builder()
                .setBootstrapServers(bootstrap).setTopics(params.get("checkin.topic", "fw-checkin"))
                .setGroupId(groupId + "-checkin")
                .setStartingOffsets(
                        org.apache.flink.connector.kafka.source.enumerator.initializer.OffsetsInitializer.latest())
                .setValueOnlyDeserializer(new SimpleStringSchema()).setProperties(props).build();
        KafkaSource<OtaSyncRecords.CarEvent> inventorySource = inventorySource(params, bootstrap, groupId, props);
        KafkaSource<String> controlSource = controlSource(params, bootstrap, groupId, props);

        DataStream<OtaSyncRecords.CarEvent> checkins = env
                .fromSource(checkinSource, WatermarkStrategy.noWatermarks(), "OTA Checkin Source")
                .uid("ota-sync-checkin-source")
                .flatMap(new CheckinParser()).uid("ota-sync-checkin-parser").name("OTA Checkin Parser");
        DataStream<OtaSyncRecords.CarEvent> inventory = env
                .fromSource(inventorySource, WatermarkStrategy.noWatermarks(), "OTA Inventory Source")
                .uid("ota-sync-inventory-source");
        DataStream<OtaSyncRecords.Broadcast> control = env
                .fromSource(controlSource, WatermarkStrategy.noWatermarks(), "OTA Control Source")
                .uid("ota-sync-control-source")
                .flatMap(new ControlParser()).uid("ota-sync-control-parser").name("OTA Control Parser")
                .flatMap(new OtaSyncCohortReload(params.getRequired("ota.campaigns.table"),
                        params.get("ota.assignments.bucket", ""), region,
                        params.getLong("ota.signal.freshness.ms", DEFAULT_SIGNAL_FRESHNESS_MS)))
                .uid("ota-sync-cohort-reload").name("OTA Cohort Reload");
        DataStream<OtaSyncRecords.Broadcast> refresh = env
                .addSource(new OtaSyncCampaignSource(params.getRequired("ota.campaigns.table"),
                        params.get("ota.assignments.bucket", ""), region,
                        params.getLong("ota.campaigns.refresh.ms", DEFAULT_CAMPAIGN_REFRESH_MS),
                        params.getLong("ota.signal.freshness.ms", DEFAULT_SIGNAL_FRESHNESS_MS)),
                        "OTA Campaign Refresh")
                .uid("ota-sync-campaign-refresh").setParallelism(1);

        DataStream<OtaSyncRecords.Broadcast> broadcastInput = control.union(refresh);
        DataStream<OtaSyncRecords.Candidate> candidates = checkins.union(inventory)
                .keyBy(new CarKey())
                .connect(broadcastInput.broadcast(OtaSyncVinFunction.CAMPAIGNS, OtaSyncVinFunction.CONTROL))
                .process(new OtaSyncVinFunction(params.getRequired("lks.vehicle.state.table"), region,
                        params.getLong("ota.signals.cache.ms", 5_000L),
                        params.getLong("ota.signal.freshness.ms", DEFAULT_SIGNAL_FRESHNESS_MS),
                        params.get("vehicles.table", ""), params.get("ota.vehicle.status.table", "")))
                .uid("ota-sync-vin-stage").name("OTA VIN Stage")
                .setMaxParallelism(OtaTypes.KEYED_MAX_PARALLELISM);
        DataStream<OtaOfferSink.Publish> offers = candidates
                .keyBy(new WaveKey())
                .connect(broadcastInput.broadcast(OtaSyncVinFunction.CAMPAIGNS, OtaSyncVinFunction.CONTROL))
                .process(new OtaSyncWaveFunction(params.getDouble("ota.global.admissions.per.second", 20.0),
                        params.getInt("ota.admission.burst", 20)))
                .uid("ota-sync-wave-admission").name("OTA Wave Admission")
                .setMaxParallelism(OtaTypes.KEYED_MAX_PARALLELISM);
        offers.addSink(new OtaOfferSink(params.getRequired("iot.endpoint"), region))
                .uid("ota-sync-offer-publisher").name("OTA Offer Publisher");
    }

    /** Keys car events by VIN. */
    static final class CarKey implements KeySelector<OtaSyncRecords.CarEvent, String> {
        private static final long serialVersionUID = 1L;

        @Override
        public String getKey(OtaSyncRecords.CarEvent e) {
            return e.vin;
        }
    }

    /** Keys candidates by {@code <campaignId>#<wave>}. */
    static final class WaveKey implements KeySelector<OtaSyncRecords.Candidate, String> {
        private static final long serialVersionUID = 1L;

        @Override
        public String getKey(OtaSyncRecords.Candidate c) {
            return c.waveKey();
        }
    }

    /** Drops {@code fw-checkin} records that do not parse. */
    static final class CheckinParser implements FlatMapFunction<String, OtaSyncRecords.CarEvent> {
        private static final long serialVersionUID = 1L;

        @Override
        public void flatMap(String value, Collector<OtaSyncRecords.CarEvent> out) {
            OtaSyncRecords.CarEvent e = OtaSyncRecords.parseCheckin(value);
            if (e != null) {
                out.collect(e);
            }
        }
    }

    /** Drops {@code ota-control} records that do not parse or have an unknown type. */
    static final class ControlParser
            extends org.apache.flink.api.common.functions.RichFlatMapFunction<String, OtaSyncRecords.Broadcast> {
        private static final long serialVersionUID = 1L;
        private transient OtaMetrics metrics;

        @Override
        public void open(org.apache.flink.configuration.Configuration parameters) throws Exception {
            super.open(parameters);
            metrics = new OtaSyncMetrics.Flink(getRuntimeContext().getMetricGroup());
        }

        @Override
        public void flatMap(String value, Collector<OtaSyncRecords.Broadcast> out) {
            OtaSyncRecords.Control c = OtaSyncRecords.parseControl(value, metrics);
            if (c != null) {
                out.collect(OtaSyncRecords.Broadcast.of(c));
            }
        }
    }

    /** {@code ota-inventory}: key = thing name, value = {@code OtaInventory}; malformed records are dropped. */
    static final class InventoryDeserializer implements KafkaRecordDeserializationSchema<OtaSyncRecords.CarEvent> {
        private static final long serialVersionUID = 1L;

        @Override
        public void deserialize(org.apache.kafka.clients.consumer.ConsumerRecord<byte[], byte[]> record,
                Collector<OtaSyncRecords.CarEvent> out) {
            OtaSyncRecords.CarEvent e = OtaSyncRecords.parseInventory(record.key(), record.value());
            if (e != null) {
                out.collect(e);
            }
        }

        @Override
        public org.apache.flink.api.common.typeinfo.TypeInformation<OtaSyncRecords.CarEvent> getProducedType() {
            return org.apache.flink.api.common.typeinfo.TypeInformation.of(OtaSyncRecords.CarEvent.class);
        }
    }

    /** One LKS {@code SIGNAL#} item value. */
    @org.apache.flink.api.common.typeinfo.TypeInfo(OtaTypes.Factory.class)
    public static final class Signal implements Serializable {
        private static final long serialVersionUID = 1L;
        public final double value;
        public final long carTimeMs;

        public Signal(double value, long carTimeMs) {
            this.value = value;
            this.carTimeMs = carTimeMs;
        }
    }

    /** A RUNNING OTA campaign as the VIN stage sees it (row from {@code ota-campaigns} plus its S3 assignment). */
    public static final class Campaign implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String campaignId;
        /** targetId -> required installed version. */
        public final Map<String, String> fromVersions;
        /** Frozen VIN -> wave assignment resolved by the OTA API at start. */
        public final Map<String, Integer> assignment;
        public final boolean includeLateJoiners;
        public final long signalFreshnessMs;
        public final boolean hasInstallWindow;
        /**
         * Waves halted by a processed {@code WaveHalted} record, wave -> the halt's {@code holdIssuedAtMs} (D27 W1,
         * D30); never null. A {@code WaveOpened} for the wave with a newer authorization removes the entry.
         */
        public final Map<Integer, Long> haltedWaves;
        /**
         * Latest processed {@code WaveOpened} authorization {@code issuedAtMs} per wave; never null. Kept so a
         * {@code WaveHalted} replayed after a newer {@code WaveOpened} stays cleared (D30: latest of each key wins,
         * whatever the arrival order).
         */
        public final Map<Integer, Long> openedWaves;
        /**
         * The stored {@code CampaignCancelled} record's {@code issuedAtMs}, or null when the campaign is not
         * cancelled. A cancelled campaign yields {@link Kind#CANCEL} at every checkin of a car in its assignment
         * (security cycle 1 W1).
         */
        public final Long cancelIssuedAtMs;

        public Campaign(String campaignId, Map<String, String> fromVersions, Map<String, Integer> assignment,
                boolean includeLateJoiners, long signalFreshnessMs, boolean hasInstallWindow) {
            this(campaignId, fromVersions, assignment, includeLateJoiners, signalFreshnessMs, hasInstallWindow,
                    Collections.<Integer, Long>emptyMap());
        }

        public Campaign(String campaignId, Map<String, String> fromVersions, Map<String, Integer> assignment,
                boolean includeLateJoiners, long signalFreshnessMs, boolean hasInstallWindow,
                Map<Integer, Long> haltedWaves) {
            this(campaignId, fromVersions, assignment, includeLateJoiners, signalFreshnessMs, hasInstallWindow,
                    haltedWaves, Collections.<Integer, Long>emptyMap());
        }

        public Campaign(String campaignId, Map<String, String> fromVersions, Map<String, Integer> assignment,
                boolean includeLateJoiners, long signalFreshnessMs, boolean hasInstallWindow,
                Map<Integer, Long> haltedWaves, Map<Integer, Long> openedWaves) {
            this(campaignId, fromVersions, assignment, includeLateJoiners, signalFreshnessMs, hasInstallWindow,
                    haltedWaves, openedWaves, null);
        }

        public Campaign(String campaignId, Map<String, String> fromVersions, Map<String, Integer> assignment,
                boolean includeLateJoiners, long signalFreshnessMs, boolean hasInstallWindow,
                Map<Integer, Long> haltedWaves, Map<Integer, Long> openedWaves, Long cancelIssuedAtMs) {
            this.cancelIssuedAtMs = cancelIssuedAtMs;
            this.campaignId = campaignId;
            this.fromVersions = fromVersions;
            this.assignment = assignment;
            this.includeLateJoiners = includeLateJoiners;
            this.signalFreshnessMs = signalFreshnessMs;
            this.hasInstallWindow = hasInstallWindow;
            this.haltedWaves = Collections.unmodifiableMap(new java.util.HashMap<>(haltedWaves));
            this.openedWaves = Collections.unmodifiableMap(new java.util.HashMap<>(openedWaves));
        }
    }

    /** VIN-keyed state: inventory, terminal campaigns, LKS signals and the registry's IANA time zone. */
    public static final class CarState implements Serializable {
        private static final long serialVersionUID = 1L;
        /** targetId -> installed software version (from {@code ota-inventory}). */
        public final Map<String, String> installed;
        /** campaignIds for which the car has reported a terminal state. */
        public final java.util.Set<String> terminalCampaigns;
        /** LKS signal id -> latest item. */
        public final Map<Integer, Signal> signals;
        /** IANA time zone from the registry row, or null. */
        public final String timeZone;

        public CarState(Map<String, String> installed, java.util.Set<String> terminalCampaigns,
                Map<Integer, Signal> signals, String timeZone) {
            this.installed = installed;
            this.terminalCampaigns = terminalCampaigns;
            this.signals = signals;
            this.timeZone = timeZone;
        }
    }

    /** What the VIN stage decided for one campaign. */
    public enum Kind {
        /** Passed to wave admission. */
        CANDIDATE,
        /** {@code fromVersion} does not match. Metric {@link OtaMetrics#REFUSED_NOT_APPLICABLE}. */
        REFUSED_NOT_APPLICABLE,
        /** An install-rule signal or the time zone is missing or stale; fails closed. Metric {@link OtaMetrics#REFUSED_RULES_UNKNOWN}. */
        REFUSED_RULES_UNKNOWN,
        /** The car already reported a terminal state for this campaign. */
        SKIPPED_TERMINAL,
        /** The car is not in the campaign's (frozen) assignment. */
        NOT_IN_COHORT,
        /**
         * The car's wave is halted: emit {@code HOLD} at this checkin, whether or not the car was admitted (D27 W1,
         * D30; wins over D7). Takes precedence over {@link #SKIPPED_TERMINAL} and {@link #REFUSED_NOT_APPLICABLE}.
         * Metric {@link OtaMetrics#HOLD_AT_CHECKIN}.
         */
        HOLD,
        /**
         * The campaign is cancelled: emit {@code CANCEL} with the {@code CampaignCancelled} record's
         * {@code issuedAtMs} at every checkin of a car in the assignment, admitted or not (security cycle 1 W1).
         * Takes precedence over {@link #HOLD}, {@link #SKIPPED_TERMINAL} and {@link #REFUSED_NOT_APPLICABLE}.
         */
        CANCEL
    }

    /** VIN-stage outcome for one campaign. */
    public static final class Outcome implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String vin;
        public final String campaignId;
        /** Wave from the assignment, or -1 when not in it. */
        public final int wave;
        public final Kind kind;
        /**
         * For {@link Kind#HOLD}: the halt's {@code holdIssuedAtMs} from the {@code WaveHalted} record, used as the
         * {@code HOLD}'s {@code issuedAtMs} (never the checkin time, D30). Null for every other kind.
         */
        public final Long holdIssuedAtMs;
        /** For {@link Kind#CANCEL}: the {@code CampaignCancelled} record's {@code issuedAtMs}. Null otherwise. */
        public final Long cancelIssuedAtMs;

        public Outcome(String vin, String campaignId, int wave, Kind kind) {
            this(vin, campaignId, wave, kind, null);
        }

        public Outcome(String vin, String campaignId, int wave, Kind kind, Long holdIssuedAtMs) {
            this(vin, campaignId, wave, kind, holdIssuedAtMs, null);
        }

        public Outcome(String vin, String campaignId, int wave, Kind kind, Long holdIssuedAtMs,
                Long cancelIssuedAtMs) {
            this.cancelIssuedAtMs = cancelIssuedAtMs;
            this.vin = vin;
            this.campaignId = campaignId;
            this.wave = wave;
            this.kind = kind;
            this.holdIssuedAtMs = holdIssuedAtMs;
        }

        /**
         * The {@code offerId} sent for this outcome: {@link OtaOfferIds#of} over {@code (campaignId, wave, vin)} for
         * {@link Kind#CANDIDATE}, {@link Kind#HOLD} and {@link Kind#CANCEL} (a checkin {@code HOLD} or
         * {@code CANCEL} reuses the offer's id, D31).
         *
         * @throws IllegalStateException for any other kind (nothing is sent)
         */
        public String offerId() {
            if (kind != Kind.CANDIDATE && kind != Kind.HOLD && kind != Kind.CANCEL) {
                throw new IllegalStateException("no offer is sent for " + kind);
            }
            return OtaOfferIds.of(campaignId, wave, vin);
        }
    }

    /** The VIN-keyed decision logic, free of Flink so it is unit-testable; T5.4 wraps it in a keyed function. */
    public static final class VinStage implements Serializable {
        private static final long serialVersionUID = 1L;

        private final OtaMetrics metrics;

        public VinStage(OtaMetrics metrics) {
            this.metrics = java.util.Objects.requireNonNull(metrics, "metrics");
        }

        /**
         * Evaluates a checkin from {@code vin} at checkin time {@code checkinMs} (processing time {@code nowMs}) against
         * every RUNNING campaign. A checkin older than {@link #CHECKIN_FRESHNESS_MS} returns no outcomes.
         */
        public List<Outcome> onCheckin(String vin, long checkinMs, long nowMs, CarState car, List<Campaign> running) {
            if (nowMs - checkinMs > CHECKIN_FRESHNESS_MS) {
                return Collections.emptyList();
            }
            List<Outcome> out = new java.util.ArrayList<>(running.size());
            for (Campaign c : running) {
                out.add(evaluate(vin, checkinMs, car, c));
            }
            return out;
        }

        private Outcome evaluate(String vin, long checkinMs, CarState car, Campaign c) {
            Integer wave = c.assignment.get(vin);
            if (wave == null) {
                return new Outcome(vin, c.campaignId, -1, Kind.NOT_IN_COHORT);
            }
            // Security cycle 1 W1: a cancelled campaign yields CANCEL for every car in its assignment, admitted or
            // not, ahead of HOLD, terminal and not-applicable; it carries the record's issuedAtMs.
            if (c.cancelIssuedAtMs != null) {
                return new Outcome(vin, c.campaignId, wave, Kind.CANCEL, null, c.cancelIssuedAtMs);
            }
            // D27 W1, D30: a halted wave yields HOLD for every car in it, admitted or not, ahead of terminal and
            // not-applicable; the HOLD carries the halt's holdIssuedAtMs, not this checkin's time.
            Long holdIssuedAtMs = c.haltedWaves.get(wave);
            if (holdIssuedAtMs != null) {
                metrics.inc(OtaMetrics.HOLD_AT_CHECKIN);
                return new Outcome(vin, c.campaignId, wave, Kind.HOLD, holdIssuedAtMs);
            }
            if (c.openedWaves.isEmpty() && c.haltedWaves.isEmpty()) {
                // Prompt 421: a campaign with no wave authorization known can offer nothing (a stall). Only RUNNING
                // campaigns reach here: runningFor lists another row only when this car's wave is halted (HOLD above).
                metrics.inc(OtaSyncMetrics.CHECKIN_NO_WAVE_OPEN);
            }
            if (car.terminalCampaigns != null && car.terminalCampaigns.contains(c.campaignId)) {
                return new Outcome(vin, c.campaignId, wave, Kind.SKIPPED_TERMINAL);
            }
            if (!applicable(car, c)) {
                metrics.inc(OtaMetrics.REFUSED_NOT_APPLICABLE);
                return new Outcome(vin, c.campaignId, wave, Kind.REFUSED_NOT_APPLICABLE);
            }
            if (!rulesKnown(checkinMs, car, c)) {
                metrics.inc(OtaMetrics.REFUSED_RULES_UNKNOWN);
                return new Outcome(vin, c.campaignId, wave, Kind.REFUSED_RULES_UNKNOWN);
            }
            return new Outcome(vin, c.campaignId, wave, Kind.CANDIDATE);
        }

        /** Every target the campaign names is installed at exactly its {@code fromVersion}. */
        private static boolean applicable(CarState car, Campaign c) {
            if (car.installed == null || c.fromVersions == null || c.fromVersions.isEmpty()) {
                return false;
            }
            for (Map.Entry<String, String> e : c.fromVersions.entrySet()) {
                String installed = car.installed.get(e.getKey());
                if (installed == null || !installed.equals(e.getValue())) {
                    return false;
                }
            }
            return true;
        }

        /**
         * D8: all five install-rule signals present and no older than the campaign's freshness limit (by
         * {@code carTimeMs}, against the checkin's car time), and a valid IANA time zone when the campaign has an
         * install window. Anything else is unknown and fails closed.
         */
        private static boolean rulesKnown(long checkinMs, CarState car, Campaign c) {
            if (car.signals == null) {
                return false;
            }
            for (Integer id : INSTALL_RULE_SIGNAL_IDS) {
                Signal s = car.signals.get(id);
                if (s == null || Double.isNaN(s.value) || checkinMs - s.carTimeMs > c.signalFreshnessMs) {
                    return false;
                }
            }
            if (c.hasInstallWindow) {
                if (car.timeZone == null || car.timeZone.isEmpty()) {
                    return false;
                }
                try {
                    java.time.ZoneId.of(car.timeZone);
                } catch (java.time.DateTimeException e) {
                    return false;
                }
            }
            return true;
        }

        /**
         * Applies a {@code CohortUpdated} record from {@code ota-control}: returns the campaign with its reloaded
         * assignment. A campaign without {@code includeLateJoiners} keeps its frozen cohort.
         */
        public Campaign onCohortUpdated(Campaign current, Map<String, Integer> reloadedAssignment) {
            if (!current.includeLateJoiners) {
                return current;
            }
            return new Campaign(current.campaignId, current.fromVersions,
                    Collections.unmodifiableMap(new java.util.HashMap<>(reloadedAssignment)),
                    current.includeLateJoiners, current.signalFreshnessMs, current.hasInstallWindow,
                    current.haltedWaves, current.openedWaves, current.cancelIssuedAtMs);
        }

        /**
         * Applies a {@code CampaignCancelled} record from {@code ota-control}: returns the campaign cancelled at
         * {@code issuedAtMs} (the latest wins), so every later checkin of a car in its assignment yields
         * {@link Kind#CANCEL} (security cycle 1 W1). A cancel is never undone.
         */
        public Campaign onCampaignCancelled(Campaign current, long issuedAtMs) {
            if (current.cancelIssuedAtMs != null && current.cancelIssuedAtMs >= issuedAtMs) {
                return current;
            }
            return new Campaign(current.campaignId, current.fromVersions, current.assignment,
                    current.includeLateJoiners, current.signalFreshnessMs, current.hasInstallWindow,
                    current.haltedWaves, current.openedWaves, issuedAtMs);
        }

        /**
         * Applies a {@code WaveHalted} record from {@code ota-control} carrying {@code holdIssuedAtMs}: returns the
         * campaign with {@code wave} halted at that time, so every later checkin of a car in that wave yields
         * {@link Kind#HOLD} with {@link Outcome#holdIssuedAtMs} equal to it (D27 W1, D30).
         */
        public Campaign onWaveHalted(Campaign current, int wave, long holdIssuedAtMs) {
            Long existing = current.haltedWaves.get(wave);
            if (existing != null && existing >= holdIssuedAtMs) {
                return current; // an older or equal replay never lowers the stored halt time
            }
            Long openedAt = current.openedWaves.get(wave);
            if (openedAt != null && openedAt > holdIssuedAtMs) {
                return current; // a strictly newer WaveOpened already superseded this halt (arrived out of order)
            }
            Map<Integer, Long> halted = new java.util.HashMap<>(current.haltedWaves);
            halted.put(wave, holdIssuedAtMs);
            return with(current, halted, current.openedWaves);
        }

        /**
         * Applies a {@code WaveOpened} record from {@code ota-control} whose authorization has
         * {@code authorizationIssuedAtMs}. If {@code wave} is halted and the authorization is newer than the halt's
         * {@code holdIssuedAtMs} (strictly later), the halt is cleared and checkins stop yielding {@link Kind#HOLD}
         * (D30, cycle 2 review W3). An older or equal authorization leaves the halt in place (R-C3 latest wins).
         */
        public Campaign onWaveOpened(Campaign current, int wave, long authorizationIssuedAtMs) {
            Map<Integer, Long> opened = current.openedWaves;
            Long prevOpen = opened.get(wave);
            if (prevOpen == null || authorizationIssuedAtMs > prevOpen) {
                opened = new java.util.HashMap<>(opened);
                opened.put(wave, authorizationIssuedAtMs);
            }
            Map<Integer, Long> halted = current.haltedWaves;
            Long haltedAt = halted.get(wave);
            if (haltedAt != null && authorizationIssuedAtMs > haltedAt) {
                halted = new java.util.HashMap<>(halted);
                halted.remove(wave);
            }
            return (opened == current.openedWaves && halted == current.haltedWaves) ? current
                    : with(current, halted, opened);
        }

        private static Campaign with(Campaign c, Map<Integer, Long> halted, Map<Integer, Long> opened) {
            return new Campaign(c.campaignId, c.fromVersions, c.assignment, c.includeLateJoiners,
                    c.signalFreshnessMs, c.hasInstallWindow, halted, opened, c.cancelIssuedAtMs);
        }
    }
}
