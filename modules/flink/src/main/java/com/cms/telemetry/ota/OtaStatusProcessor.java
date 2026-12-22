// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.io.Serializable;
import java.math.BigDecimal;
import java.math.RoundingMode;
import java.util.ArrayList;
import java.util.EnumSet;
import java.util.HashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.function.LongSupplier;

import org.apache.flink.api.common.eventtime.WatermarkStrategy;
import org.apache.flink.api.common.functions.FlatMapFunction;
import org.apache.flink.api.common.serialization.DeserializationSchema;
import org.apache.flink.api.common.serialization.SimpleStringSchema;
import org.apache.flink.api.common.typeinfo.TypeInformation;
import org.apache.flink.api.java.functions.KeySelector;
import org.apache.flink.api.java.utils.ParameterTool;
import org.apache.flink.connector.base.DeliveryGuarantee;
import org.apache.flink.connector.kafka.sink.KafkaRecordSerializationSchema;
import org.apache.flink.connector.kafka.sink.KafkaSink;
import org.apache.flink.connector.kafka.source.KafkaSource;
import org.apache.flink.connector.kafka.source.enumerator.initializer.OffsetsInitializer;
import org.apache.flink.connector.kafka.source.reader.deserializer.KafkaRecordDeserializationSchema;
import org.apache.flink.streaming.api.datastream.DataStream;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.apache.flink.util.Collector;
import org.apache.kafka.clients.consumer.OffsetResetStrategy;

import com.google.protobuf.InvalidProtocolBufferException;
import com.meridian.ota.v1.OtaState;
import com.meridian.ota.v1.OtaStatus;

import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.ConditionalCheckFailedException;
import software.amazon.awssdk.services.dynamodb.model.GetItemRequest;
import software.amazon.awssdk.services.dynamodb.model.GetItemResponse;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemRequest;

/**
 * OTA status app (SDV OTA v1a spec D5, D7, D28, D29, "Flink apps"). Reads {@code ota-status},
 * {@code ota-critical-events} and {@code ota-control}; a VIN-keyed stage mirrors each car's state machine (dropping
 * duplicate and out-of-order {@code seq}); a wave-keyed stage evaluates sliding-window health, halts a wave that
 * crosses a threshold and writes {@code WAVE_READY#<n>} evidence for a wave that finished healthy.
 *
 * <p>D29: this processor writes the campaigns table only with {@code UpdateItem}, only {@code status} (and only
 * {@code RUNNING -> HALTED}, conditional on {@code RUNNING}), the halt history and {@code WAVE_READY#*}. It never writes
 * {@code RUNNING}.
 */
public final class OtaStatusProcessor {

    public static final String STATUS_RUNNING = "RUNNING";
    public static final String STATUS_HALTED = "HALTED";

    private OtaStatusProcessor() {
    }

    /** Job name shown by Managed Flink. */
    public static final String JOB_NAME = "CMS OTA Status";

    /**
     * Entry point, reached through UniversalProcessor with {@code PROCESSOR_TYPE=OtaStatusProcessor}. Reads
     * {@code consumer.config.0} on Managed Flink, the arguments locally ({@link OtaJobParams}).
     */
    public static void main(String[] args) throws Exception {
        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        buildJob(env, OtaJobParams.load(args, env));
        env.execute(JOB_NAME);
    }

    /** Default sliding window and slide of the wave health check ("Flink apps" item 3). */
    public static final long DEFAULT_WINDOW_MS = 900_000L;
    public static final long DEFAULT_SLIDE_MS = 60_000L;
    /** Default stall window: no status for this long counts a progressing car as failed. */
    public static final long DEFAULT_STALL_MS = 1_800_000L;
    /** Default post-install watch window, used only when the campaign row has no {@code watchWindowMs}. */
    public static final long DEFAULT_WATCH_WINDOW_MS = 3_600_000L;

    /** Metric names of the wave stage. */
    public static final String METRIC_STALLED_CARS = "StalledCars";
    public static final String METRIC_THRESHOLDS_MALFORMED = "ThresholdsMalformed";
    public static final String METRIC_CAMPAIGN_READ_FAILED = "CampaignReadFailed";
    public static final String METRIC_HALT_RECOVERED = "HaltRecovered";
    /**
     * A status dropped because its VIN is not a signed member of the wave it names (security cycle 1, Group 5S T1):
     * neither written to {@code ota-vehicle-status} nor counted by the wave stage.
     */
    public static final String METRIC_STATUS_NOT_MEMBER = "StatusNotMember";

    /**
     * Operator uids in StreamGraph order. Pinned by OtaStatusUidTest: changing one breaks savepoint restore (R4).
     */
    public static final List<String> OPERATOR_UIDS = java.util.Collections.unmodifiableList(java.util.Arrays.asList(
            "ota-status-status-source", "ota-status-critical-source", "ota-status-critical-parser",
            "ota-status-control-source", "ota-status-control-parser", "ota-status-vehicle-status",
            "ota-status-wave-health", "ota-status-control-publisher"));

    /**
     * Builds the job exactly as main() will (T5.5). Parameters (default in brackets):
     * <ul>
     *   <li>{@code bootstrap.servers}, {@code group.id} [{@code ota-status-processor}]: MSK with IAM auth
     *       ({@code security.protocol}, {@code sasl.*} as OtaSyncProcessor); each source uses
     *       {@code <group.id>-<source>}, starting at the committed offset, else earliest.</li>
     *   <li>{@code status.topic} [{@code ota-status}], {@code critical.events.topic} [{@code ota-critical-events}],
     *       {@code control.topic} [{@code ota-control}]: the control topic is read (broadcast) and written
     *       ({@code WaveHalted}, key {@code <cid>#<wave>#HALT}).</li>
     *   <li>{@code ota.campaigns.table} (required): halt writes, wave membership counts. {@code ota.vehicle.status.table}
     *       (required). {@code ota.assignments.bucket} (required at open): the wave assignments
     *       ({@code ota/assignments/<cid>/wave-<n>.json}) that define wave membership.</li>
     *   <li>{@code ota.status.max.wave} [32]: highest wave number tried when resolving a status's wave from its
     *       {@code offerId}.</li>
     *   <li>{@code ota.status.failure.rate} [0.2], {@code ota.status.critical.event.rate} [0.05],
     *       {@code ota.status.window.ms} [900000], {@code ota.status.slide.ms} [60000]: wave health thresholds.
     *       {@code ota.status.max.critical.events} [-1: use the rate], {@code ota.status.min.terminal} [1],
     *       {@code ota.status.watch.window.ms} [3600000]: fallbacks used only for a field the campaign row's
     *       {@code thresholds} / {@code watchWindowMs} lacks (the row's {@code maxFailureRate} replaces
     *       {@code ota.status.failure.rate}). {@code ota.status.stall.ms} [1800000]: an admitted car with no status
     *       for this long in a progressing state counts as failed.</li>
     *   <li>{@code aws.region} [{@code us-west-2}]. {@code iot.endpoint} is not used: HOLDs reach cars through the
     *       sync app.</li>
     * </ul>
     */
    public static void buildJob(StreamExecutionEnvironment env, ParameterTool params) {
        String bootstrap = params.get("bootstrap.servers", "localhost:9092");
        String groupId = params.get("group.id", "ota-status-processor");
        String region = params.get("aws.region", "us-west-2");
        String controlTopic = params.get("control.topic", "ota-control");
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
        OffsetsInitializer fromCommitted = OffsetsInitializer.committedOffsets(OffsetResetStrategy.EARLIEST);

        KafkaSource<OtaStatusRecords.VinInput> statusSource = KafkaSource.<OtaStatusRecords.VinInput>builder()
                .setBootstrapServers(bootstrap).setTopics(params.get("status.topic", "ota-status"))
                .setGroupId(groupId + "-status").setStartingOffsets(fromCommitted)
                .setDeserializer(new StatusDeserializer()).setProperties(props).build();
        KafkaSource<String> criticalSource = KafkaSource.<String>builder()
                .setBootstrapServers(bootstrap).setTopics(params.get("critical.events.topic", "ota-critical-events"))
                .setGroupId(groupId + "-critical").setStartingOffsets(fromCommitted)
                .setValueOnlyDeserializer(new SimpleStringSchema()).setProperties(props).build();
        KafkaSource<String> controlSource = KafkaSource.<String>builder()
                .setBootstrapServers(bootstrap).setTopics(controlTopic)
                .setGroupId(groupId + "-control").setStartingOffsets(fromCommitted)
                .setValueOnlyDeserializer(new SimpleStringSchema()).setProperties(props).build();

        DataStream<OtaStatusRecords.VinInput> statuses = env
                .fromSource(statusSource, WatermarkStrategy.noWatermarks(), "OTA Status Source")
                .uid("ota-status-status-source");
        DataStream<OtaStatusRecords.VinInput> critical = env
                .fromSource(criticalSource, WatermarkStrategy.noWatermarks(), "OTA Critical Events Source")
                .uid("ota-status-critical-source")
                .flatMap(new CriticalParser()).uid("ota-status-critical-parser").name("OTA Critical Events Parser");
        DataStream<OtaSyncRecords.Control> control = env
                .fromSource(controlSource, WatermarkStrategy.noWatermarks(), "OTA Control Source")
                .uid("ota-status-control-source")
                .flatMap(new ControlParser()).uid("ota-status-control-parser").name("OTA Control Parser");

        DataStream<OtaStatusRecords.WaveInput> carStates = statuses.union(critical)
                .keyBy(new VinKey())
                .process(new OtaStatusVinFunction(params.getRequired("ota.vehicle.status.table"), region,
                        params.getInt("ota.status.max.wave", 32), membership(params, region)))
                .uid("ota-status-vehicle-status").name("OTA Vehicle Status")
                .setMaxParallelism(OtaTypes.KEYED_MAX_PARALLELISM);
        Thresholds thresholds = new Thresholds(params.getDouble("ota.status.failure.rate", 0.2),
                params.getDouble("ota.status.critical.event.rate", 0.05),
                params.getLong("ota.status.window.ms", DEFAULT_WINDOW_MS),
                params.getLong("ota.status.slide.ms", DEFAULT_SLIDE_MS),
                params.getLong("ota.status.stall.ms", DEFAULT_STALL_MS),
                params.getLong("ota.status.max.critical.events", -1L),
                params.getLong("ota.status.min.terminal", 1L),
                params.getLong("ota.status.watch.window.ms", DEFAULT_WATCH_WINDOW_MS));
        DataStream<OtaStatusRecords.ControlOut> controlRecords = carStates
                .keyBy(new WaveKey())
                .connect(control.broadcast(OtaStatusWaveFunction.CONTROL))
                .process(new OtaStatusWaveFunction(params.getRequired("ota.campaigns.table"), region, thresholds,
                        membership(params, region)))
                .uid("ota-status-wave-health").name("OTA Wave Health")
                .setMaxParallelism(OtaTypes.KEYED_MAX_PARALLELISM);

        KafkaSink<OtaStatusRecords.ControlOut> controlSink = KafkaSink.<OtaStatusRecords.ControlOut>builder()
                .setBootstrapServers(bootstrap)
                .setRecordSerializer(new ControlSerializer(controlTopic))
                .setKafkaProducerConfig(props)
                // A WaveHalted or WaveReady emitted before a checkpoint is flushed before that checkpoint completes.
                .setDeliveryGuarantee(DeliveryGuarantee.AT_LEAST_ONCE)
                .build();
        controlRecords.sinkTo(controlSink).uid("ota-status-control-publisher").name("OTA Control Publisher");
    }

    /**
     * The wave membership source of both keyed stages: {@code ota.campaigns.table} (stored authorization's
     * {@code signedVinCount}) and {@code ota.assignments.bucket} (the wave's assignment file). An empty bucket fails the
     * operators at open (fail closed).
     */
    static OtaStatusMembership.Loader membership(ParameterTool params, String region) {
        return new OtaStatusMembership.Aws(params.getRequired("ota.campaigns.table"),
                params.get("ota.assignments.bucket", ""), region);
    }

    /** Keys VIN-stage input by VIN. */
    static final class VinKey implements KeySelector<OtaStatusRecords.VinInput, String> {
        private static final long serialVersionUID = 1L;

        @Override
        public String getKey(OtaStatusRecords.VinInput in) {
            return in.vin;
        }
    }

    /** Keys wave-stage input by {@code <campaignId>#<wave>}. */
    static final class WaveKey implements KeySelector<OtaStatusRecords.WaveInput, String> {
        private static final long serialVersionUID = 1L;

        @Override
        public String getKey(OtaStatusRecords.WaveInput in) {
            return in.waveKey();
        }
    }

    /** Drops {@code ota-critical-events} records that do not parse. */
    static final class CriticalParser implements FlatMapFunction<String, OtaStatusRecords.VinInput> {
        private static final long serialVersionUID = 1L;

        @Override
        public void flatMap(String value, Collector<OtaStatusRecords.VinInput> out) {
            OtaStatusRecords.VinInput in = OtaStatusRecords.parseCritical(value);
            if (in != null) {
                out.collect(in);
            }
        }
    }

    /** Drops {@code ota-control} records that do not parse or have an unknown type. */
    static final class ControlParser implements FlatMapFunction<String, OtaSyncRecords.Control> {
        private static final long serialVersionUID = 1L;

        @Override
        public void flatMap(String value, Collector<OtaSyncRecords.Control> out) {
            OtaSyncRecords.Control c = OtaSyncRecords.parseControl(value);
            if (c != null) {
                out.collect(c);
            }
        }
    }

    /**
     * {@code ota-status}: key = thing name, value = {@code OtaStatus}. A malformed record is dropped and counted
     * ({@link OtaMetrics#STATUS_MALFORMED}); nothing it contains can fail the source (D31).
     */
    static final class StatusDeserializer
            implements KafkaRecordDeserializationSchema<OtaStatusRecords.VinInput> {
        private static final long serialVersionUID = 1L;
        private transient OtaMetrics metrics;

        @Override
        public void open(DeserializationSchema.InitializationContext context) {
            metrics = new OtaSyncMetrics.Flink(context.getMetricGroup());
        }

        @Override
        public void deserialize(org.apache.kafka.clients.consumer.ConsumerRecord<byte[], byte[]> record,
                Collector<OtaStatusRecords.VinInput> out) {
            OtaStatusRecords.VinInput in = toInput(record.key(), record.value(), metrics);
            if (in != null) {
                out.collect(in);
            }
        }

        /** The conversion {@link #deserialize} does; never throws. */
        static OtaStatusRecords.VinInput toInput(byte[] key, byte[] value, OtaMetrics metrics) {
            OtaStatusRecords.StatusEvent ev = OtaStatusRecords.toStatusEvent(key, value, metrics);
            return ev == null ? null : OtaStatusRecords.VinInput.status(ev);
        }

        @Override
        public TypeInformation<OtaStatusRecords.VinInput> getProducedType() {
            return TypeInformation.of(OtaStatusRecords.VinInput.class);
        }
    }

    /** Writes a {@code WaveHalted} record to {@code ota-control} under its compacted key. */
    static final class ControlSerializer
            implements KafkaRecordSerializationSchema<OtaStatusRecords.ControlOut> {
        private static final long serialVersionUID = 1L;
        private final String topic;

        ControlSerializer(String topic) {
            this.topic = topic;
        }

        @Override
        public org.apache.kafka.clients.producer.ProducerRecord<byte[], byte[]> serialize(
                OtaStatusRecords.ControlOut element, KafkaSinkContext context, Long timestamp) {
            return new org.apache.kafka.clients.producer.ProducerRecord<>(topic,
                    element.key.getBytes(java.nio.charset.StandardCharsets.UTF_8),
                    element.json.getBytes(java.nio.charset.StandardCharsets.UTF_8));
        }
    }

    /**
     * Decodes one {@code ota-status} payload (D31). A malformed, truncated or deeply nested record is dropped: this
     * returns null and increments {@link OtaMetrics#STATUS_MALFORMED}, and never throws, so the job keeps running.
     */
    public static OtaStatus decodeStatus(byte[] payload, OtaMetrics metrics) {
        try {
            if (payload == null) {
                throw new InvalidProtocolBufferException("null payload");
            }
            return OtaStatus.parseFrom(payload);
        } catch (InvalidProtocolBufferException | RuntimeException | StackOverflowError e) {
            metrics.inc(OtaMetrics.STATUS_MALFORMED);
            return null;
        }
    }

    // ------------------------------------------------------------------ VIN stage

    /** What the VIN stage does with one {@code OtaStatus}. */
    public enum SeqDecision {
        /** Newer {@code seq} for this {@code offer_id}: apply and write {@code ota-vehicle-status}. */
        APPLY,
        /** Same {@code seq} as the last applied one. */
        DROP_DUPLICATE,
        /** Lower {@code seq} than the last applied one. */
        DROP_OUT_OF_ORDER
    }

    /** Per-car mirror; keyed by VIN, holds the last applied {@code seq} per {@code offer_id}. */
    @org.apache.flink.api.common.typeinfo.TypeInfo(OtaTypes.Factory.class)
    public static final class VinStatusStage implements Serializable {
        private static final long serialVersionUID = 1L;

        /** Package-private: written by OtaCodecs.VinStatusStageCodec. */
        final Map<String, Long> lastSeqByOffer = new HashMap<>();

        public VinStatusStage() {
        }

        /** Decides and, on {@link SeqDecision#APPLY}, records {@code status.getSeq()} for its offer. */
        public SeqDecision onStatus(OtaStatus status) {
            SeqDecision d = decide(status);
            if (d == SeqDecision.APPLY) {
                lastSeqByOffer.put(status.getOfferId(), status.getSeq());
            }
            return d;
        }

        /** As {@link #onStatus} without recording anything (a dropped non-member status leaves no seq). */
        public SeqDecision decide(OtaStatus status) {
            long seq = status.getSeq();
            Long last = lastSeqByOffer.get(status.getOfferId());
            if (last != null) {
                if (seq == last) {
                    return SeqDecision.DROP_DUPLICATE;
                }
                if (seq < last) {
                    return SeqDecision.DROP_OUT_OF_ORDER;
                }
            }
            return SeqDecision.APPLY;
        }
    }

    // ----------------------------------------------------------------- wave stage

    /** Campaign thresholds the wave stage evaluates against. */
    public static final class Thresholds implements Serializable {
        private static final long serialVersionUID = 1L;
        /** Failure rate (0..1) over cars that reached a terminal state or stalled. */
        public final double failureRate;
        /** Post-install critical events per installed car within the watch window. */
        public final double criticalEventRate;
        public final long windowMs;
        public final long slideMs;
        /** No status for this long in a progressing state counts an admitted car as failed. */
        public final long stallMs;
        /** Fallback for the row's {@code maxCriticalEvents}; negative means "use {@link #criticalEventRate}". */
        public final long maxCriticalEvents;
        /** Fallback for the row's {@code minTerminal}. */
        public final long minTerminal;
        /** Fallback for the row's {@code watchWindowMs}. */
        public final long watchWindowMs;

        public Thresholds(double failureRate, double criticalEventRate, long windowMs, long slideMs) {
            this(failureRate, criticalEventRate, windowMs, slideMs, DEFAULT_STALL_MS, -1L, 1L,
                    DEFAULT_WATCH_WINDOW_MS);
        }

        public Thresholds(double failureRate, double criticalEventRate, long windowMs, long slideMs, long stallMs,
                long maxCriticalEvents, long minTerminal, long watchWindowMs) {
            if (stallMs <= 0 || minTerminal < 0 || watchWindowMs < 0) {
                throw new IllegalArgumentException("stall must be positive, minTerminal and watch window >= 0");
            }
            this.failureRate = failureRate;
            this.criticalEventRate = criticalEventRate;
            this.windowMs = windowMs;
            this.slideMs = slideMs;
            this.stallMs = stallMs;
            this.maxCriticalEvents = maxCriticalEvents;
            this.minTerminal = minTerminal;
            this.watchWindowMs = watchWindowMs;
        }
    }

    /**
     * Thresholds in force for one wave: the campaign row's {@code thresholds{maxFailureRate, maxCriticalEvents,
     * minTerminal}} and {@code watchWindowMs} (shape of {@code services/ota/signing.py}), each field falling back to the
     * job parameter only when the row lacks it.
     */
    public static final class Effective implements Serializable {
        private static final long serialVersionUID = 1L;
        public final BigDecimal maxFailureRate;
        /** Null: no absolute cap, use the job's critical-event rate. */
        public final Long maxCriticalEvents;
        public final long minTerminal;
        public final long watchWindowMs;
        public final double criticalEventRate;

        Effective(BigDecimal maxFailureRate, Long maxCriticalEvents, long minTerminal, long watchWindowMs,
                double criticalEventRate) {
            this.maxFailureRate = maxFailureRate;
            this.maxCriticalEvents = maxCriticalEvents;
            this.minTerminal = minTerminal;
            this.watchWindowMs = watchWindowMs;
            this.criticalEventRate = criticalEventRate;
        }

        /** True if {@code failed / terminal} exceeds {@link #maxFailureRate} (exact arithmetic). */
        boolean failureRateExceeded(long failed, long terminal) {
            return terminal > 0 && BigDecimal.valueOf(failed)
                    .compareTo(maxFailureRate.multiply(BigDecimal.valueOf(terminal))) > 0;
        }

        boolean criticalExceeded(long critical, long installed) {
            if (maxCriticalEvents != null) {
                return critical > maxCriticalEvents;
            }
            return installed > 0 && (double) critical / installed > criticalEventRate;
        }

        /**
         * Parses the projected campaign row; null (fail closed) when a present field is malformed. A field the row
         * lacks takes the job parameter from {@code fallback}.
         */
        static Effective parse(Map<String, AttributeValue> item, Thresholds fallback) {
            BigDecimal maxRate = BigDecimal.valueOf(fallback.failureRate);
            Long maxCritical = fallback.maxCriticalEvents >= 0 ? fallback.maxCriticalEvents : null;
            long minTerminal = fallback.minTerminal;
            long watch = fallback.watchWindowMs;
            Map<String, AttributeValue> row = item == null ? Map.of() : item;
            try {
                AttributeValue th = row.get("thresholds");
                if (th != null) {
                    if (!th.hasM()) {
                        return null;
                    }
                    Map<String, AttributeValue> m = th.m();
                    if (m.containsKey("maxFailureRate")) {
                        AttributeValue v = m.get("maxFailureRate");
                        String text = v.n() != null ? v.n() : v.s();
                        if (text == null) {
                            return null;
                        }
                        maxRate = new BigDecimal(text.trim());
                        if (maxRate.signum() < 0 || maxRate.compareTo(BigDecimal.ONE) > 0) {
                            return null;
                        }
                    }
                    if (m.containsKey("maxCriticalEvents")) {
                        maxCritical = nonNegativeInt(m.get("maxCriticalEvents"));
                    }
                    if (m.containsKey("minTerminal")) {
                        minTerminal = nonNegativeInt(m.get("minTerminal"));
                    }
                }
                if (row.containsKey("watchWindowMs")) {
                    watch = nonNegativeInt(row.get("watchWindowMs"));
                }
            } catch (NumberFormatException | ArithmeticException malformed) {
                return null;
            }
            return new Effective(maxRate, maxCritical, minTerminal, watch, fallback.criticalEventRate);
        }

        private static long nonNegativeInt(AttributeValue v) {
            if (v == null || v.n() == null) {
                throw new NumberFormatException("not a number");
            }
            long x = new BigDecimal(v.n()).longValueExact();
            if (x < 0) {
                throw new NumberFormatException("negative");
            }
            return x;
        }
    }

    /** {@code WaveHalted} record published to the compacted {@code ota-control} topic (D7). */
    public static final class WaveHalted implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String campaignId;
        public final int wave;
        public final long decidedAtMs;
        public final String reason;
        /** The {@code issuedAtMs} every {@code HOLD} of this halt carries, read after the halt write commits (D30). */
        public final long holdIssuedAtMs;

        public WaveHalted(String campaignId, int wave, long decidedAtMs, String reason, long holdIssuedAtMs) {
            this.campaignId = campaignId;
            this.wave = wave;
            this.decidedAtMs = decidedAtMs;
            this.reason = reason;
            this.holdIssuedAtMs = holdIssuedAtMs;
        }

        /** Compacted {@code ota-control} key, separate from the wave's OPEN key (D30). */
        public String controlKey() {
            return campaignId + "#" + wave + "#HALT";
        }
    }

    /** A {@code HOLD} to send to one admitted car that has not started activation (D7). */
    public static final class Hold implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String vin;
        public final String campaignId;
        public final int wave;
        /** Cloud epoch ms; taken after the halt write commits (D29). */
        public final long issuedAtMs;

        public Hold(String vin, String campaignId, int wave, long issuedAtMs) {
            this.vin = vin;
            this.campaignId = campaignId;
            this.wave = wave;
            this.issuedAtMs = issuedAtMs;
        }

        /** The {@code offerId} this {@code HOLD} carries: {@link OtaOfferIds#of} over its {@code (campaignId, wave, vin)}. */
        public String offerId() {
            return OtaOfferIds.of(campaignId, wave, vin);
        }
    }

    /** Evidence stored in {@code WAVE_READY#<n>} (D28 W1). */
    public static final class ReadyEvidence implements Serializable {
        private static final long serialVersionUID = 1L;
        public final long terminalCount;
        public final double failureRate;
        public final long criticalEventCount;
        public final long watchWindowEndMs;
        /** Failed cars among {@link #terminalCount}; -1 when unknown (not written). */
        public final long failedCount;
        /** Decimal text written as {@code failureRate}. */
        final String failureRateText;

        public ReadyEvidence(long terminalCount, double failureRate, long criticalEventCount, long watchWindowEndMs) {
            this(terminalCount, failureRate, criticalEventCount, watchWindowEndMs, -1L,
                    BigDecimal.valueOf(failureRate).toPlainString());
        }

        private ReadyEvidence(long terminalCount, double failureRate, long criticalEventCount, long watchWindowEndMs,
                long failedCount, String failureRateText) {
            this.terminalCount = terminalCount;
            this.failureRate = failureRate;
            this.criticalEventCount = criticalEventCount;
            this.watchWindowEndMs = watchWindowEndMs;
            this.failedCount = failedCount;
            this.failureRateText = failureRateText;
        }

        /**
         * Evidence from counts. The rate is {@code failed / terminal} rounded half-even to 6 places, which is how
         * {@code signing.py} re-derives it from {@code ota-vehicle-status} ({@code quantize} to the written exponent).
         */
        public static ReadyEvidence of(long terminalCount, long failedCount, long criticalEventCount,
                long watchWindowEndMs) {
            BigDecimal rate = BigDecimal.valueOf(failedCount).divide(BigDecimal.valueOf(terminalCount), 6,
                    RoundingMode.HALF_EVEN);
            return new ReadyEvidence(terminalCount, rate.doubleValue(), criticalEventCount, watchWindowEndMs,
                    failedCount, rate.toPlainString());
        }
    }

    /** Where {@code WaveHalted} and {@code HOLD} go (Kafka {@code ota-control} and the IoT offer topic in T5.5). */
    public interface Outputs extends Serializable {
        void waveHalted(WaveHalted record);

        void hold(Hold hold);

        /**
         * A {@code WaveReady} wake-up for {@code ota-control} (D28 W1, D30): wave {@code waveToOpen} of
         * {@code campaignId} has its {@code WAVE_READY#<waveToOpen>} attribute. {@link OtaStatusWaveFunction}'s
         * outputs publish it; the default (test recorders that do not look at readiness) drops it.
         */
        default void waveReady(String campaignId, int waveToOpen, long readyAtMs) {
        }

        /** Adds one to the counter {@code name} (for example {@link #METRIC_STALLED_CARS}). */
        default void metric(String name) {
        }
    }

    /** Result of a {@code WAVE_READY#<n>} write attempt. */
    public enum ReadyOutcome {
        /** The write committed. */
        WRITTEN,
        /** The condition failed because the attribute already exists: never retried. */
        EXISTS,
        /** The condition failed otherwise (row not RUNNING, for example operator-halted): retried next slide. */
        NOT_RUNNING,
        /** Before the evidence's watch-window end: nothing written. */
        NOT_DUE
    }

    /**
     * Writes to {@code cms-<stage>-ota-campaigns} with {@code UpdateItem} only (D29): the halt (conditional on
     * {@code status = RUNNING}) and the conditional {@code WAVE_READY#<n>} attribute.
     */
    public static final class CampaignTableWriter implements Serializable {
        private static final long serialVersionUID = 1L;
        private final String tableName;

        public CampaignTableWriter(String tableName) {
            if (tableName == null || tableName.isEmpty()) {
                throw new IllegalArgumentException("tableName is empty");
            }
            this.tableName = tableName;
        }

        private static Map<String, AttributeValue> key(String campaignId) {
            return Map.of("campaignId", AttributeValue.builder().s(campaignId).build());
        }

        private static AttributeValue n(long v) {
            return AttributeValue.builder().n(Long.toString(v)).build();
        }

        /**
         * Sets {@code status = HALTED} and appends to the halt history, conditional on {@code status = RUNNING}.
         * Returns false when the condition fails (already halted, cancelled or not running).
         */
        public boolean writeHalt(DynamoDbClient ddb, String campaignId, int wave, long decidedAtMs, String reason) {
            AttributeValue entry = AttributeValue.builder().m(Map.of(
                    "wave", n(wave),
                    "kind", AttributeValue.builder().s("SYSTEM").build(),
                    "decidedAtMs", n(decidedAtMs),
                    "reason", AttributeValue.builder().s(reason).build())).build();
            Map<String, AttributeValue> values = new HashMap<>();
            values.put(":halted", AttributeValue.builder().s(STATUS_HALTED).build());
            values.put(":running", AttributeValue.builder().s(STATUS_RUNNING).build());
            values.put(":empty", AttributeValue.builder().l(List.of()).build());
            values.put(":entry", AttributeValue.builder().l(List.of(entry)).build());
            UpdateItemRequest request = UpdateItemRequest.builder()
                    .tableName(tableName)
                    .key(key(campaignId))
                    .updateExpression("SET #status = :halted, #hh = list_append(if_not_exists(#hh, :empty), :entry)")
                    .conditionExpression("#status = :running")
                    .expressionAttributeNames(Map.of("#status", "status", "#hh", "haltHistory"))
                    .expressionAttributeValues(values)
                    .build();
            try {
                OtaStatusRecords.withRetry(() -> ddb.updateItem(request));
                return true;
            } catch (ConditionalCheckFailedException notRunning) {
                return false;
            }
        }

        /**
         * Writes {@code WAVE_READY#<wave>} with {@code evidence}, conditional on {@code status = RUNNING} and the
         * attribute not existing. Returns false (and writes nothing) when {@code nowMs} is before the evidence's
         * watch-window end, or when the condition fails.
         */
        public boolean writeWaveReady(DynamoDbClient ddb, String campaignId, int wave, ReadyEvidence evidence,
                long nowMs) {
            return writeWaveReadyOutcome(ddb, campaignId, wave, evidence, nowMs) == ReadyOutcome.WRITTEN;
        }

        /**
         * As {@link #writeWaveReady}, telling the failures apart: after a failed condition the row is read (strongly
         * consistent) and the outcome is {@link ReadyOutcome#EXISTS} if {@code WAVE_READY#<wave>} is already there,
         * otherwise {@link ReadyOutcome#NOT_RUNNING} (also when that read fails: a retry is a no-op conditional write).
         */
        public ReadyOutcome writeWaveReadyOutcome(DynamoDbClient ddb, String campaignId, int wave,
                ReadyEvidence evidence, long nowMs) {
            if (nowMs < evidence.watchWindowEndMs) {
                return ReadyOutcome.NOT_DUE;
            }
            Map<String, AttributeValue> fields = new HashMap<>();
            fields.put("terminalCount", n(evidence.terminalCount));
            fields.put("failureRate", AttributeValue.builder().n(evidence.failureRateText).build());
            fields.put("criticalEventCount", n(evidence.criticalEventCount));
            fields.put("watchWindowEndMs", n(evidence.watchWindowEndMs));
            fields.put("writtenAtMs", n(nowMs));
            if (evidence.failedCount >= 0) {
                fields.put("failedCount", n(evidence.failedCount));
            }
            AttributeValue ev = AttributeValue.builder().m(fields).build();
            UpdateItemRequest request = UpdateItemRequest.builder()
                    .tableName(tableName)
                    .key(key(campaignId))
                    .updateExpression("SET #ready = :evidence")
                    .conditionExpression("#status = :running AND attribute_not_exists(#ready)")
                    .expressionAttributeNames(Map.of("#status", "status", "#ready", "WAVE_READY#" + wave))
                    .expressionAttributeValues(Map.of(
                            ":evidence", ev,
                            ":running", AttributeValue.builder().s(STATUS_RUNNING).build()))
                    .build();
            try {
                OtaStatusRecords.withRetry(() -> ddb.updateItem(request));
                return ReadyOutcome.WRITTEN;
            } catch (ConditionalCheckFailedException notRunningOrWritten) {
                return readyExists(ddb, campaignId, wave) ? ReadyOutcome.EXISTS : ReadyOutcome.NOT_RUNNING;
            }
        }

        private boolean readyExists(DynamoDbClient ddb, String campaignId, int wave) {
            try {
                GetItemResponse r = OtaStatusRecords.withRetry(() -> ddb.getItem(GetItemRequest.builder()
                        .tableName(tableName)
                        .key(key(campaignId))
                        .consistentRead(true)
                        .projectionExpression("#status, #ready")
                        .expressionAttributeNames(Map.of("#status", "status", "#ready", "WAVE_READY#" + wave))
                        .build()));
                return r.hasItem() && r.item() != null && r.item().containsKey("WAVE_READY#" + wave);
            } catch (RuntimeException readFailed) {
                return false;
            }
        }

        /**
         * Number of waves on the campaign row (strongly consistent {@code GetItem} of {@code waves}; 0 when the row or
         * the list is absent). {@code signing.py} refuses a {@code WaveReady} for a wave past this count. A read
         * failure throws.
         */
        public int waveCount(DynamoDbClient ddb, String campaignId) {
            GetItemResponse r = OtaStatusRecords.withRetry(() -> ddb.getItem(GetItemRequest.builder()
                    .tableName(tableName)
                    .key(key(campaignId))
                    .consistentRead(true)
                    .projectionExpression("#w")
                    .expressionAttributeNames(Map.of("#w", "waves"))
                    .build()));
            if (!r.hasItem() || r.item() == null) {
                return 0;
            }
            AttributeValue waves = r.item().get("waves");
            return waves != null && waves.hasL() ? waves.l().size() : 0;
        }

        /**
         * Strongly consistent read of the campaign row's {@code status}, {@code haltHistory}, {@code thresholds} and
         * {@code watchWindowMs} ({@code GetItem}, which D29 leaves the role). Empty map when the row is absent.
         */
        public Map<String, AttributeValue> readRow(DynamoDbClient ddb, String campaignId) {
            GetItemResponse r = OtaStatusRecords.withRetry(() -> ddb.getItem(GetItemRequest.builder()
                    .tableName(tableName)
                    .key(key(campaignId))
                    .consistentRead(true)
                    .projectionExpression("#status, #hh, #th, #ww")
                    .expressionAttributeNames(Map.of("#status", "status", "#hh", "haltHistory",
                            "#th", "thresholds", "#ww", "watchWindowMs"))
                    .build()));
            return r.hasItem() && r.item() != null ? r.item() : Map.of();
        }
    }

    /** The signed VIN count {@code m} of a wave; 0 when it has no valid signed membership. Throws on a read failure. */
    @FunctionalInterface
    public interface SignedVinCount {
        long of(String campaignId, int wave, long nowMs) throws Exception;
    }

    /** Wave-keyed health logic, free of Flink so it is unit-testable; T5.5 wraps it in a keyed function. */
    @org.apache.flink.api.common.typeinfo.TypeInfo(OtaTypes.Factory.class)
    public static final class WaveStage implements Serializable {
        private static final long serialVersionUID = 1L;

        /** Failures counted by the failure rate (D7); a stalled car counts as failed too. */
        private static final Set<OtaState> FAILED = EnumSet.of(OtaState.OTA_STATE_FAILED, OtaState.OTA_STATE_ROLLED_BACK);
        private static final Set<OtaState> TERMINAL = EnumSet.of(OtaState.OTA_STATE_FAILED,
                OtaState.OTA_STATE_ROLLED_BACK, OtaState.OTA_STATE_INSTALLED);
        /** States at or past activation: a HOLD no longer stops these cars (D7, Q6). */
        private static final Set<OtaState> PAST_HOLD_POINT = EnumSet.of(OtaState.OTA_STATE_ACTIVATING,
                OtaState.OTA_STATE_CONFIRMING, OtaState.OTA_STATE_INSTALLED, OtaState.OTA_STATE_FAILED,
                OtaState.OTA_STATE_ROLLING_BACK, OtaState.OTA_STATE_ROLLED_BACK);
        /**
         * States a car moves through on its own; silence in one of them for {@code stallMs} is a stall. Waiting states
         * (STAGED, AWAITING_SAFE_POINT, DEFERRED_RULES, HELD) can legitimately last hours (install window) and do not
         * stall.
         */
        private static final Set<OtaState> PROGRESSING = EnumSet.of(OtaState.OTA_STATE_OFFERED,
                OtaState.OTA_STATE_DOWNLOADING, OtaState.OTA_STATE_VERIFIED, OtaState.OTA_STATE_STAGING,
                OtaState.OTA_STATE_ACTIVATING, OtaState.OTA_STATE_CONFIRMING, OtaState.OTA_STATE_ROLLING_BACK);

        // Package-private data fields: OtaCodecs.WaveStageCodec writes every one of them (R-C2, no Kryo).
        final String campaignId;
        final int wave;
        final Thresholds thresholds;
        /**
         * Behaviour, not data: never written to Flink state (OtaCodecs) and re-attached by the owning function after a
         * state read ({@link #attach}). Java serialization (tests only) still carries them.
         */
        private CampaignTableWriter writer;
        private Outputs outputs;
        /**
         * The wave's signed VIN count source (behaviour, not state; {@link #attachMembers}). Without one no
         * {@code WAVE_READY} is written (fail closed).
         */
        private transient SignedVinCount signedVinCount;
        final Set<String> admitted = new LinkedHashSet<>();
        final Map<String, OtaState> state = new HashMap<>();
        /**
         * Kafka (ingest) time of each car's latest status, capped at processing time. Used ONLY for the stall check
         * ({@code now - at >= stallMs}), so downtime of this app does not look like silence from the car.
         */
        final Map<String, Long> stateAtMs = new HashMap<>();
        /**
         * Processing (arrival) time of each car's latest status: window membership and {@link #afterReopen} of its
         * terminal evidence, so evidence read late (after downtime) still counts in the window it is read in.
         */
        final Map<String, Long> arrivedAtMs = new HashMap<>();
        /** Processing (arrival) time of each car's first {@code INSTALLED} status. */
        final Map<String, Long> installedAtMs = new HashMap<>();
        /** Car time of each car's first {@code INSTALLED} status; 0 = unknown or unsynchronised car clock. */
        final Map<String, Long> installedAtCarMs = new HashMap<>();
        final Map<String, List<Long>> criticalEvents = new HashMap<>();
        /**
         * Processing (arrival) time of each episode in {@link #criticalEvents}, same index; 0 or missing = unknown
         * (the episode is then placed on the cloud clock by the install's car-time offset).
         */
        final Map<String, List<Long>> criticalArrivedAtMs = new HashMap<>();
        /** Processing time at which each car in {@link #stalled} was first judged stalled (its evidence time). */
        final Map<String, Long> stalledAtMs = new HashMap<>();
        /** De-duplication keys ({@link OtaStatusRecords#episodeDedupKey}) of the episodes in {@link #criticalEvents}. */
        final Map<String, Set<String>> criticalKeys = new HashMap<>();
        boolean halted;
        final Set<String> stalled = new LinkedHashSet<>();
        /** Thresholds read from the campaign row, cached once parsed (campaign content is immutable once started). */
        Effective effective;
        /** {@code WAVE_READY#<wave + 1>} written, or already present: once per wave (cleared by a reopen). */
        boolean readyDone;
        /** The committed halt's record and HOLD targets, kept until read back from {@code ota-control}. */
        WaveHalted haltRecord;
        ArrayList<String> haltHoldVins;
        boolean haltConfirmed;
        /**
         * {@code issuedAtMs} of the newest {@code WaveOpened} that cleared a halt of this stage; 0 = never reopened. The
         * halt evaluation counts only evidence strictly after it (the evidence behind the halt does not re-halt).
         */
        long reopenedAtMs;

        public WaveStage(String campaignId, int wave, Thresholds thresholds, CampaignTableWriter writer,
                Outputs outputs) {
            this(campaignId, wave, thresholds);
            attach(writer, outputs);
        }

        /** A stage read from state: data only, {@link #attach} before use. */
        WaveStage(String campaignId, int wave, Thresholds thresholds) {
            if (campaignId == null || thresholds == null) {
                throw new IllegalArgumentException("campaignId and thresholds are required");
            }
            this.campaignId = campaignId;
            this.wave = wave;
            this.thresholds = thresholds;
        }

        /** Attaches the behaviour objects (after a state read; the constructor does it for a new stage). */
        public void attach(CampaignTableWriter writer, Outputs outputs) {
            if (writer == null || outputs == null) {
                throw new IllegalArgumentException("writer and outputs are required");
            }
            this.writer = writer;
            this.outputs = outputs;
        }

        /**
         * Attaches the source of the wave's signed VIN count {@code m} (security cycle 1, 5S T1): {@code WAVE_READY}
         * needs exactly {@code m} terminal members. Transient, re-attached by the owning function.
         */
        public void attachMembers(SignedVinCount source) {
            this.signedVinCount = source;
        }

        /** True once {@link #attach} has run. */
        public boolean attached() {
            return writer != null && outputs != null;
        }

        private void requireAttached() {
            if (!attached()) {
                throw new IllegalStateException("WaveStage used before attach()");
            }
        }

        /** Records an admitted car (so a halt knows whom to HOLD). */
        public void onAdmitted(String vin) {
            admitted.add(vin);
        }

        /**
         * Records a car's mirrored state change at cloud time {@code atMs}. Kept for any VIN (a status can arrive before
         * its admission record); only admitted VINs count in {@link #evaluate} and {@link #holdTargets}.
         */
        public void onCarState(String vin, OtaState st, long atMs) {
            onCarState(vin, st, atMs, atMs);
        }

        /**
         * As {@link #onCarState(String, OtaState, long)} with the status's car time {@code carMs} (0 = unknown or the
         * car's clock unsynchronised), which the critical-event logic compares with {@code openedAtCarMs}.
         */
        public void onCarState(String vin, OtaState st, long atMs, long carMs) {
            onCarState(vin, st, atMs, carMs, atMs);
        }

        /**
         * As {@link #onCarState(String, OtaState, long, long)}, with the status's Kafka time {@code atMs} (stall check
         * only) and its processing (arrival) time {@code arrivedMs} (window membership, reopen, install time).
         */
        public void onCarState(String vin, OtaState st, long atMs, long carMs, long arrivedMs) {
            state.put(vin, st);
            stateAtMs.put(vin, atMs);
            arrivedAtMs.put(vin, arrivedMs);
            if (st == OtaState.OTA_STATE_INSTALLED && !installedAtMs.containsKey(vin)) {
                installedAtMs.put(vin, arrivedMs);
                installedAtCarMs.put(vin, Math.max(0L, carMs));
            }
        }

        /** Records a critical-event episode opened at car time {@code openedAtCarMs}, keyed by its open time. */
        public void onCriticalEvent(String vin, long openedAtCarMs) {
            onCriticalEvent(vin, openedAtCarMs, OtaStatusRecords.episodeDedupKey(null, null, openedAtCarMs));
        }

        /**
         * Records a critical-event episode opened at car time {@code openedAtCarMs} once per {@code episodeKey} per car
         * (a redelivered or re-forwarded record of the same episode counts once). Arrival time unknown.
         */
        public void onCriticalEvent(String vin, long openedAtCarMs, String episodeKey) {
            onCriticalEvent(vin, openedAtCarMs, episodeKey, 0L);
        }

        /** As {@link #onCriticalEvent(String, long, String)}, arrived at processing time {@code arrivedMs}. */
        public void onCriticalEvent(String vin, long openedAtCarMs, String episodeKey, long arrivedMs) {
            if (episodeKey != null && !criticalKeys.computeIfAbsent(vin, k -> new LinkedHashSet<>()).add(episodeKey)) {
                return;
            }
            List<Long> opened = criticalEvents.computeIfAbsent(vin, k -> new ArrayList<>());
            List<Long> arrived = criticalArrivedAtMs.computeIfAbsent(vin, k -> new ArrayList<>());
            while (arrived.size() < opened.size()) {
                arrived.add(0L); // episodes recorded without an arrival time (state written before this field)
            }
            opened.add(openedAtCarMs);
            arrived.add(arrivedMs);
        }

        /** Arrival time of episode {@code i} of {@code vin}; 0 = unknown. */
        private long episodeArrivedAt(String vin, int i) {
            List<Long> l = criticalArrivedAtMs.get(vin);
            return l != null && i < l.size() ? l.get(i) : 0L;
        }

        /**
         * True if episode {@code i} of {@code vin}, opened at car time {@code opened}, counts for the car's install at
         * car time {@code installCarMs}: inside the watch window by car time ({@link #inWatchWindow}), or opened at or
         * before the install car time but arrived after the car's {@code INSTALLED} status arrived (a car clock still
         * wrong after the install's reboot must not hide the episode; fail closed).
         */
        private boolean episodeCounts(String vin, int i, long opened, long installCarMs, long watchWindowMs) {
            if (inWatchWindow(opened, installCarMs, watchWindowMs)) {
                return true;
            }
            Long installArrived = installedAtMs.get(vin);
            long arrived = episodeArrivedAt(vin, i);
            return opened <= installCarMs && arrived > 0 && installArrived != null && arrived > installArrived;
        }

        /**
         * True if episode {@code opened} (car ms) falls in the car's watch window after its install at car time
         * {@code installCarMs}, comparing car time with car time. An unknown install car time (0) counts the episode
         * (fail closed).
         */
        static boolean inWatchWindow(long opened, long installCarMs, long watchWindowMs) {
            if (installCarMs <= 0) {
                return true;
            }
            return opened > installCarMs && opened <= installCarMs + watchWindowMs;
        }

        /**
         * A {@code WaveOpened} for this wave with authorization {@code openIssuedAtMs} (D30, resume). If this stage holds
         * a halt and {@code openIssuedAtMs} is strictly greater than both that halt's {@code holdIssuedAtMs} and the last
         * reopen, the halt is cleared (and the ready attempt with it) and later evaluations count only evidence after
         * {@code openIssuedAtMs}. Equal or older, or no halt held: no change. Idempotent.
         */
        public void onReopened(long openIssuedAtMs) {
            if (!halted && haltRecord == null) {
                return;
            }
            long latestHalt = Math.max(haltRecord == null ? 0L : haltRecord.holdIssuedAtMs, reopenedAtMs);
            if (openIssuedAtMs <= latestHalt) {
                return;
            }
            halted = false;
            haltRecord = null;
            haltHoldVins = null;
            haltConfirmed = false;
            readyDone = false;
            reopenedAtMs = openIssuedAtMs;
        }

        /** True if evidence at {@code atMs} counts toward a halt: after the last reopen (D30). */
        private boolean afterReopen(long atMs) {
            return atMs > reopenedAtMs;
        }

        /**
         * Evaluates the window ending at {@code nowMs} (slide timer) against the campaign row's thresholds (job
         * parameters only for fields the row lacks; a malformed row halts and readies nothing). On a crossing:
         * conditional halt write; only if it commits, record and emit {@code WaveHalted} and a {@code HOLD} per admitted
         * car not yet activating, with {@code issuedAtMs} read from {@code clock} after the write. If the halt condition
         * fails because the row is already HALTED by this processor for this wave (a halt committed before a crash lost
         * its state), the halt is recovered and published. A recorded halt not yet read back from {@code ota-control}
         * ({@link #confirmHaltPublished}) is republished unchanged on every call. With no crossing and the whole wave
         * terminal past its watch window, writes {@code WAVE_READY#<wave + 1>} once. Returns true if this call emitted a
         * {@code WaveHalted}.
         */
        public boolean evaluate(DynamoDbClient ddb, long nowMs, LongSupplier clock) {
            return evaluate(ddb, nowMs, clock, true);
        }

        /**
         * As {@link #evaluate(DynamoDbClient, long, LongSupplier)}; with {@code countStalls} false (the restore grace of
         * {@link OtaStatusWaveFunction}) no car is judged stalled and the stalled set is left as it is.
         */
        public boolean evaluate(DynamoDbClient ddb, long nowMs, LongSupplier clock, boolean countStalls) {
            requireAttached();
            if (halted) {
                return publishHalt();
            }
            Effective th = effective(ddb);
            if (th == null) {
                return false;
            }
            long windowStart = nowMs - thresholds.windowMs;
            long terminal = 0;
            long failed = 0;
            long installed = 0;
            long critical = 0;
            for (String vin : admitted) {
                OtaState st = state.get(vin);
                Long at = stateAtMs.get(vin);
                // Window membership and reopen use arrival (processing) time; the Kafka time is for the stall check.
                Long arrived = arrivedAtMs.containsKey(vin) ? arrivedAtMs.get(vin) : at;
                if (st != null && TERMINAL.contains(st) && arrived >= windowStart && arrived <= nowMs
                        && afterReopen(arrived)) {
                    terminal++;
                    if (FAILED.contains(st)) {
                        failed++;
                    }
                }
                if (!countStalls) {
                    // Restore grace: silence since the checkpoint may be this app's downtime, not the car's.
                } else if (st != null && PROGRESSING.contains(st) && nowMs - at >= thresholds.stallMs) {
                    if (stalled.add(vin)) {
                        outputs.metric(METRIC_STALLED_CARS);
                        stalledAtMs.put(vin, nowMs);
                    }
                    long stallAt = stalledAtMs.containsKey(vin) ? stalledAtMs.get(vin) : at + thresholds.stallMs;
                    if (stallAt >= windowStart && afterReopen(stallAt)) {
                        terminal++;
                        failed++;
                    }
                } else {
                    stalled.remove(vin);
                    stalledAtMs.remove(vin);
                }
                Long installedAt = installedAtMs.get(vin);
                // Only cars whose watch window [install, install + watch] overlaps the evaluation window count (D7).
                if (installedAt != null && installedAt <= nowMs && installedAt + th.watchWindowMs >= windowStart) {
                    installed++;
                    long installCar = installedAtCarMs.getOrDefault(vin, 0L);
                    List<Long> episodes = criticalEvents.getOrDefault(vin, List.of());
                    for (int i = 0; i < episodes.size(); i++) {
                        long opened = episodes.get(i);
                        // Only episodes opened after this car's install and inside its watch window count (D7), car
                        // time against car time, or arrived after the INSTALLED did. An unknown install car time
                        // counts the episode (fail closed). Window membership is the episode's arrival time; one
                        // without it is placed on the cloud clock by the install's offset.
                        if (!episodeCounts(vin, i, opened, installCar, th.watchWindowMs)) {
                            continue;
                        }
                        long arrivedEp = episodeArrivedAt(vin, i);
                        long cloudAt = arrivedEp > 0 ? arrivedEp : installedAt + (opened - installCar);
                        if (installCar <= 0 || (cloudAt >= windowStart && afterReopen(cloudAt))) {
                            critical++;
                        }
                    }
                }
            }
            String reason = null;
            if (th.failureRateExceeded(failed, terminal)) {
                reason = "FAILURE_RATE";
            } else if (th.criticalExceeded(critical, installed)) {
                reason = "CRITICAL_EVENT_RATE";
            }
            if (reason == null) {
                writeReadyIfDue(ddb, th, nowMs, clock);
                return false;
            }
            boolean haltWritten;
            try {
                haltWritten = writer.writeHalt(ddb, campaignId, wave, nowMs, reason);
            } catch (RuntimeException e) {
                if (!OtaStatusRecords.isValidation(e)) {
                    throw e; // retryable after the retries: OtaStatusWaveFunction re-evaluates next slide
                }
                outputs.metric(OtaStatusRecords.STATUS_WRITE_REJECTED);
                return false;
            }
            if (!haltWritten) {
                return recoverHalt(ddb, clock);
            }
            halted = true;
            // D29/D30: read after the halt write commits, so it is later than any authorization stored on the row.
            recordHalt(nowMs, reason, clock.getAsLong());
            return publishHalt();
        }

        /** Marks the recorded halt published once {@code ota-control} shows a halt at least as new. */
        public void confirmHaltPublished(long controlHoldIssuedAtMs) {
            if (haltRecord != null && controlHoldIssuedAtMs >= haltRecord.holdIssuedAtMs) {
                haltConfirmed = true;
            }
        }

        /** True while a committed halt has not been read back from {@code ota-control}. */
        public boolean haltUnconfirmed() {
            return haltRecord != null && !haltConfirmed;
        }

        public boolean isHalted() {
            return halted;
        }

        private void recordHalt(long decidedAtMs, String reason, long holdIssuedAtMs) {
            haltRecord = new WaveHalted(campaignId, wave, decidedAtMs, reason, holdIssuedAtMs);
            haltHoldVins = new ArrayList<>(holdTargets());
        }

        /** Emits the recorded halt (same {@code holdIssuedAtMs} and HOLD targets every time) until confirmed. */
        private boolean publishHalt() {
            if (haltRecord == null || haltConfirmed) {
                return false;
            }
            outputs.waveHalted(haltRecord);
            for (String vin : haltHoldVins) {
                outputs.hold(new Hold(vin, campaignId, wave, haltRecord.holdIssuedAtMs));
            }
            return true;
        }

        /**
         * The halt condition failed: if the row is HALTED with this processor's ({@code SYSTEM}) halt of this wave in
         * its history, a previous attempt committed and its record was lost; record it (a fresh {@code holdIssuedAtMs},
         * read now, still after the commit) and publish. Anything else (operator halt, cancel) publishes nothing.
         */
        private boolean recoverHalt(DynamoDbClient ddb, LongSupplier clock) {
            Map<String, AttributeValue> row;
            try {
                row = writer.readRow(ddb, campaignId);
            } catch (RuntimeException readFailed) {
                outputs.metric(METRIC_CAMPAIGN_READ_FAILED);
                return false;
            }
            AttributeValue status = row.get("status");
            AttributeValue history = row.get("haltHistory");
            if (status == null || !STATUS_HALTED.equals(status.s()) || history == null || !history.hasL()) {
                return false;
            }
            AttributeValue ours = null;
            for (AttributeValue entry : history.l()) {
                Map<String, AttributeValue> e = entry.hasM() ? entry.m() : Map.of();
                AttributeValue w = e.get("wave");
                AttributeValue kind = e.get("kind");
                if (w != null && Integer.toString(wave).equals(w.n()) && kind != null && "SYSTEM".equals(kind.s())) {
                    ours = entry;
                }
            }
            if (ours == null) {
                return false;
            }
            long decidedAt;
            try {
                decidedAt = Long.parseLong(ours.m().get("decidedAtMs").n());
            } catch (RuntimeException malformed) {
                return false;
            }
            AttributeValue reason = ours.m().get("reason");
            halted = true;
            recordHalt(decidedAt, reason == null || reason.s() == null ? "UNKNOWN" : reason.s(), clock.getAsLong());
            outputs.metric(METRIC_HALT_RECOVERED);
            return publishHalt();
        }

        /** Row thresholds, read once; null (fail closed, metric) when the read fails or a field is malformed. */
        private Effective effective(DynamoDbClient ddb) {
            if (effective != null) {
                return effective;
            }
            Map<String, AttributeValue> row;
            try {
                row = writer.readRow(ddb, campaignId);
            } catch (RuntimeException readFailed) {
                outputs.metric(METRIC_CAMPAIGN_READ_FAILED);
                return null;
            }
            Effective parsed = Effective.parse(row, thresholds);
            if (parsed == null) {
                outputs.metric(METRIC_THRESHOLDS_MALFORMED);
                return null;
            }
            effective = parsed;
            return parsed;
        }

        /**
         * D28 W1: once every admitted car is terminal, the terminal count equals the wave's signed VIN count
         * ({@link #attachMembers}; admitted cars are members only) and the watch window after the last install (or failure) has
         * ended, writes {@code WAVE_READY#<wave + 1>} (the attribute {@code signing.py} reads to open the next wave)
         * with the evidence, if it passes the thresholds. Counts are over the whole wave so they match
         * {@code ota-vehicle-status}. Attempted once. After the write commits or finds the attribute already there, emits
         * one {@code WaveReady} for wave {@code wave + 1} (none for the campaign's last wave); a reopen clears
         * {@link #readyDone}, so a later ready emits again.
         */
        private void writeReadyIfDue(DynamoDbClient ddb, Effective th, long nowMs, LongSupplier clock) {
            if (readyDone || admitted.isEmpty() || signedVinCount == null) {
                return;
            }
            long terminal = 0;
            long failed = 0;
            long lastAt = 0;
            for (String vin : admitted) {
                OtaState st = state.get(vin);
                if (st == null || !TERMINAL.contains(st)) {
                    return;
                }
                terminal++;
                if (FAILED.contains(st)) {
                    failed++;
                }
                Long at = installedAtMs.containsKey(vin) ? installedAtMs.get(vin)
                        : arrivedAtMs.containsKey(vin) ? arrivedAtMs.get(vin) : stateAtMs.get(vin);
                lastAt = Math.max(lastAt, at);
            }
            long watchEnd = lastAt + th.watchWindowMs;
            if (nowMs < watchEnd) {
                return;
            }
            // User call (5S T1): every signed car of the wave terminal; a silent car blocks the next wave.
            long m;
            try {
                m = signedVinCount.of(campaignId, wave, nowMs);
            } catch (Exception readFailed) {
                outputs.metric(METRIC_CAMPAIGN_READ_FAILED);
                return;
            }
            if (m < 1 || terminal != m) {
                return;
            }
            long installed = 0;
            long critical = 0;
            for (Map.Entry<String, Long> e : installedAtMs.entrySet()) {
                if (!admitted.contains(e.getKey())) {
                    continue;
                }
                installed++;
                long installCar = installedAtCarMs.getOrDefault(e.getKey(), 0L);
                List<Long> episodes = criticalEvents.getOrDefault(e.getKey(), List.of());
                for (int i = 0; i < episodes.size(); i++) {
                    if (episodeCounts(e.getKey(), i, episodes.get(i), installCar, th.watchWindowMs)) {
                        critical++;
                    }
                }
            }
            if (terminal < Math.max(1L, th.minTerminal) || th.failureRateExceeded(failed, terminal)
                    || th.criticalExceeded(critical, installed)) {
                return;
            }
            ReadyEvidence ev = ReadyEvidence.of(terminal, failed, critical, watchEnd);
            if (new BigDecimal(ev.failureRateText).compareTo(th.maxFailureRate) > 0) {
                return; // rounding pushed the written rate over the cap: signing would refuse it
            }
            long readyAtMs = Math.max(nowMs, clock.getAsLong());
            ReadyOutcome outcome;
            try {
                outcome = writer.writeWaveReadyOutcome(ddb, campaignId, wave + 1, ev, readyAtMs);
            } catch (RuntimeException e) {
                if (!OtaStatusRecords.isValidation(e)) {
                    throw e;
                }
                outputs.metric(OtaStatusRecords.STATUS_WRITE_REJECTED);
                return;
            }
            // NOT_RUNNING (for example operator-halted now) is retried next slide; a reopen also clears readyDone.
            if (outcome != ReadyOutcome.WRITTEN && outcome != ReadyOutcome.EXISTS) {
                return;
            }
            int waves;
            try {
                waves = writer.waveCount(ddb, campaignId);
            } catch (RuntimeException readFailed) {
                // Retried next slide (the rewrite is EXISTS), so the wake-up is not lost.
                outputs.metric(METRIC_CAMPAIGN_READ_FAILED);
                return;
            }
            readyDone = true;
            // The key's wave is the wave to open; the last wave has none (signing would refuse it, D28 W1).
            if (wave + 1 <= waves) {
                outputs.waveReady(campaignId, wave + 1, readyAtMs);
            }
        }

        /** Cars that would get a HOLD now. */
        public List<String> holdTargets() {
            List<String> targets = new ArrayList<>();
            for (String vin : admitted) {
                OtaState st = state.get(vin);
                if (st == null || !PAST_HOLD_POINT.contains(st)) {
                    targets.add(vin);
                }
            }
            return targets;
        }
    }
}
