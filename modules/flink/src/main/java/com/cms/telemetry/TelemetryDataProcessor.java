package com.cms.telemetry;

import com.amazonaws.services.kinesisanalytics.runtime.KinesisAnalyticsRuntime;
import org.apache.flink.api.common.eventtime.WatermarkStrategy;
import org.apache.flink.api.common.functions.RichFilterFunction;
import org.apache.flink.api.common.serialization.SimpleStringSchema;
import org.apache.flink.api.java.utils.ParameterTool;
import org.apache.flink.configuration.Configuration;
import org.apache.flink.connector.kafka.source.KafkaSource;
import org.apache.flink.connector.kafka.source.enumerator.initializer.OffsetsInitializer;
import org.apache.flink.metrics.Counter;
import org.apache.flink.metrics.MetricGroup;
import org.apache.flink.streaming.api.datastream.DataStream;
import org.apache.flink.streaming.api.environment.LocalStreamEnvironment;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.io.IOException;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Properties;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Telemetry Data Processor — reads from cms-telemetry-processed, writes to DDB telemetry table.
 * No trip management, no Redis, no vehicle updates — those are handled by TripProcessor and the Router.
 */
public class TelemetryDataProcessor {

    private static final Logger LOG = LoggerFactory.getLogger(TelemetryDataProcessor.class);
    private static final com.cms.telemetry.sink.CloudWatchLogger CW =
            com.cms.telemetry.sink.CloudWatchLogger.forProcessor("TelemetryDataProcessor");

    public static void main(String[] args) throws Exception {
        LOG.info("=== TELEMETRY DATA PROCESSOR STARTING ===");
        CW.info("TelemetryDataProcessor starting");
        CW.flush();

        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        ParameterTool params = loadParams(args, env);

        String bootstrapServers = params.get("bootstrap.servers", "localhost:9092");
        String saslJaasConfig = params.get("sasl.jaas.config", "");
        String groupId = params.get("group.id", "cms-telemetry-data-processor-consumer");

        Properties kafkaProps = new Properties();
        kafkaProps.setProperty("bootstrap.servers", bootstrapServers);
        kafkaProps.setProperty("security.protocol", "SASL_SSL");
        kafkaProps.setProperty("sasl.mechanism", "AWS_MSK_IAM");
        kafkaProps.setProperty("sasl.jaas.config", saslJaasConfig);
        kafkaProps.setProperty("sasl.client.callback.handler.class",
                "software.amazon.msk.auth.iam.IAMClientCallbackHandler");

        KafkaSource<String> source = KafkaSource.<String>builder()
                .setBootstrapServers(bootstrapServers)
                .setTopics("cms-telemetry-processed")
                .setGroupId(groupId)
                // latest(): skip the ~1M-record historical backlog on cms-telemetry-processed.
                // SKIP_RESTORE redeploys reset this earliest()-based source to offset 0,
                // burying live records behind a multi-day replay. See issues/2026-06-12-flink-domain-consumer-backlog-reset.
                .setStartingOffsets(OffsetsInitializer.latest())
                .setValueOnlyDeserializer(new SimpleStringSchema())
                .setProperties(KafkaConfig.withReconnect(kafkaProps))
                .build();

        DataStream<String> stream = env.fromSource(
                source, WatermarkStrategy.noWatermarks(), "Kafka Telemetry Source");

        // Keep telemetry frames; drop SafetyProcessor's campaign records and UDS records, and
        // report frames of unknown campaigns (see classify and TelemetryTableFilter).
        // The job sets no .uid(): its operator ids come from the topology (source -> filter ->
        // sink), which this filter class leaves unchanged, so the app's snapshots still map.
        DataStream<String> telemetryOnly = stream.filter(new TelemetryTableFilter())
                .name("Filter Safety Campaign Records");

        // Write to DDB telemetry table (with Redis trip ID lookup); every row expires ttlDays after it is written
        com.cms.telemetry.sink.DynamoDBTelemetrySink sink = buildSink(params);
        LOG.info("Telemetry rows expire {} days after they are written (TELEMETRY_TTL_DAYS)", sink.ttlDays());
        telemetryOnly.addSink(sink).name("DynamoDB Telemetry Sink");

        env.execute("Telemetry Data Processor");
    }

    /**
     * Name prefixes of the FleetWise campaigns whose frames become telemetry table rows.
     * {@code CampaignSyncProcessor.buildScheme} sends a campaign row's {@code campaignName} as
     * the scheme's sync id, so a frame's {@code campaignSyncId} is its campaign's name. This is
     * a name allowlist, not a scheme-type rule: on staging every campaign row is TIME_BASED,
     * including the {@code cms-safety-*} campaigns (SafetyProcessor's) and the UDS fetch
     * campaigns ({@code uds-dtc-*}, MaintenanceProcessor's), and their records stay out of the
     * telemetry table because they are not listed here.
     *
     * <p>{@code cms-live-vehicle-signals} is the live tier's per-car 15 s campaign
     * ({@code deployment/scripts/live_vehicle_campaign.py} {@code CAMPAIGN_NAME}); without it
     * every live-tier FleetWise frame was dropped (issue
     * {@code 2026-11-07-live-tier-fwe-telemetry-rows-dropped}). A Python test that CI's
     * {@code drift-guards} job runs pins that name to this list
     * ({@code deployment/scripts/tests/test_live_campaign_flink_filter_parity.py}).
     */
    static final List<String> TELEMETRY_TABLE_CAMPAIGN_PREFIXES = List.of(
            "cms-fleet-telemetry",
            "cms-fleet-gps",
            "cms-live-vehicle-signals");

    /**
     * Name prefixes of the campaigns whose frames stay out of the telemetry table on purpose,
     * because another processor reads them: {@code cms-safety-*} (SafetyProcessor's edge
     * detection, keyed by the event catalog's {@code scheme_name}) and {@code uds-dtc-*}
     * (MaintenanceProcessor reads the {@code uds_dtc} records FWTelemetryProcessor derives from
     * them). Their frames are dropped without a report. A name in neither this list nor
     * {@link #TELEMETRY_TABLE_CAMPAIGN_PREFIXES} is unknown: its frames get no telemetry-table row
     * and no other processor claims them, so {@link TelemetryTableFilter} reports it (the router
     * still sends every frame to the trip, safety and maintenance topics). The data-processing API's {@code POST /campaigns}
     * refuses names the pipeline would drop, from a copy of both lists
     * ({@code services/data_processing/lambda/campaign_names.py}) that a test pins to this file
     * ({@code services/data_processing/tests/test_campaign_names.py}).
     */
    // cms-critical-: critical-event car triggers (stage 2b, spec 2026-12-10-critical-events-stage-2 D6), compiled by
    // deployment/scripts/compile_critical_campaigns.py; read by FWTelemetryProcessor's full-sample record and the
    // critical-event engine's re-check, never the telemetry table.
    static final List<String> ROUTED_CAMPAIGN_PREFIXES = List.of(
            "cms-safety-",
            "uds-dtc-",
            "cms-critical-");

    /** What {@link #classify} decided for one record. */
    enum Outcome {
        /** Written to the telemetry table. */
        KEEP,
        /** A null record; nothing to write and nothing to report. */
        DROP_NULL_RECORD,
        /** A synthetic {@code uds_dtc} record; MaintenanceProcessor owns it. */
        DROP_UDS_RECORD,
        /** A {@link #ROUTED_CAMPAIGN_PREFIXES} campaign's frame. */
        DROP_ROUTED_CAMPAIGN,
        /** A campaign in neither list, or a {@code campaignSyncId} that isn't a string. */
        DROP_UNKNOWN_CAMPAIGN
    }

    /**
     * An {@link Outcome} and the {@code campaignSyncId} it was decided on: {@code null} when the
     * record has no {@code campaignSyncId} key, or its value isn't a string.
     */
    static final class Verdict {
        final Outcome outcome;
        final String campaignSyncId;

        Verdict(Outcome outcome, String campaignSyncId) {
            this.outcome = outcome;
            this.campaignSyncId = campaignSyncId;
        }
    }

    private static final Pattern CAMPAIGN_SYNC_ID =
            Pattern.compile("\"campaignSyncId\"\\s*:\\s*\"([^\"]*)\"");
    private static final Pattern VEHICLE_ID =
            Pattern.compile("\"vehicleId\"\\s*:\\s*\"([^\"]*)\"");

    /**
     * Whether a {@code cms-telemetry-processed} record becomes a telemetry table row, and why not.
     *
     * <ul>
     *   <li>A null record: {@link Outcome#DROP_NULL_RECORD}.</li>
     *   <li>{@code uds_dtc} records (synthetic, from FWTelemetryProcessor):
     *       {@link Outcome#DROP_UDS_RECORD}; MaintenanceProcessor owns them.</li>
     *   <li>No {@code campaignSyncId} key (MQTT direct, OEM): {@link Outcome#KEEP}.</li>
     *   <li>A {@code campaignSyncId} string starting with a
     *       {@link #TELEMETRY_TABLE_CAMPAIGN_PREFIXES} entry: {@link Outcome#KEEP}.</li>
     *   <li>One starting with a {@link #ROUTED_CAMPAIGN_PREFIXES} entry:
     *       {@link Outcome#DROP_ROUTED_CAMPAIGN}.</li>
     *   <li>Any other {@code campaignSyncId}, including one that isn't a string:
     *       {@link Outcome#DROP_UNKNOWN_CAMPAIGN}.</li>
     * </ul>
     * Only the {@code campaignSyncId} value decides; a campaign name appearing in another
     * field does not keep a record. The first {@code "campaignSyncId"} in the string is the
     * one read: FWTelemetryProcessor writes it as a top-level key ahead of the nested
     * {@code signals} object, and no other producer emits the key.
     */
    static Verdict classify(String json) {
        if (json == null) return new Verdict(Outcome.DROP_NULL_RECORD, null);
        if (json.contains("\"record_kind\":\"uds_dtc\"")) return new Verdict(Outcome.DROP_UDS_RECORD, null);
        if (!json.contains("\"campaignSyncId\"")) return new Verdict(Outcome.KEEP, null);
        Matcher m = CAMPAIGN_SYNC_ID.matcher(json);
        if (!m.find()) return new Verdict(Outcome.DROP_UNKNOWN_CAMPAIGN, null);
        String campaignSyncId = m.group(1);
        for (String prefix : TELEMETRY_TABLE_CAMPAIGN_PREFIXES) {
            if (campaignSyncId.startsWith(prefix)) return new Verdict(Outcome.KEEP, campaignSyncId);
        }
        for (String prefix : ROUTED_CAMPAIGN_PREFIXES) {
            if (campaignSyncId.startsWith(prefix)) {
                return new Verdict(Outcome.DROP_ROUTED_CAMPAIGN, campaignSyncId);
            }
        }
        return new Verdict(Outcome.DROP_UNKNOWN_CAMPAIGN, campaignSyncId);
    }

    /** Whether a record becomes a telemetry table row: {@link #classify} says {@link Outcome#KEEP}. */
    static boolean keepForTelemetryTable(String json) {
        return classify(json).outcome == Outcome.KEEP;
    }

    /**
     * The {@code kinesisanalytics} counter of frames dropped because their campaign is unknown.
     * Managed Flink exports only metrics under that group to CloudWatch, as
     * {@code AWS/KinesisAnalytics UnknownCampaignFramesDropped} with an {@code Application}
     * dimension; the {@code cms-{stage}-flink} stack's
     * {@code <app>-unknown-campaign-dropped} alarm fires on its increase.
     */
    static final String UNKNOWN_CAMPAIGN_METRIC = "UnknownCampaignFramesDropped";

    static Counter registerUnknownCampaignCounter(MetricGroup root) {
        return root.addGroup("kinesisanalytics").counter(UNKNOWN_CAMPAIGN_METRIC);
    }

    /**
     * The job's filter: keeps what {@link #classify} keeps, and reports each frame dropped as an
     * unknown campaign (counter plus {@link UnknownCampaignReport}). Before this, such frames
     * were dropped silently, which hid the live tier's campaign for 10 days (issue
     * {@code 2026-11-07-live-tier-fwe-telemetry-rows-dropped}).
     */
    static final class TelemetryTableFilter extends RichFilterFunction<String> {
        private static final long serialVersionUID = 1L;

        /** Set in {@link #open}; package-private so tests can inject a counter. */
        transient Counter unknownCampaignFrames;
        /** Created on first use; package-private so tests can inject a report with a log sink. */
        transient UnknownCampaignReport report;

        @Override
        public void open(Configuration parameters) {
            unknownCampaignFrames = registerUnknownCampaignCounter(getRuntimeContext().getMetricGroup());
        }

        @Override
        public boolean filter(String json) {
            Verdict v = classify(json);
            if (v.outcome == Outcome.DROP_UNKNOWN_CAMPAIGN) {
                if (unknownCampaignFrames != null) unknownCampaignFrames.inc();
                if (report == null) report = new UnknownCampaignReport(warnSink);
                report.dropped(v.campaignSyncId, sampleVehicleId(json));
            }
            return v.outcome == Outcome.KEEP;
        }
    }

    /**
     * Where a filter without an injected report sends its lines: {@link #warn}. Tests replace it,
     * because {@code warn} also writes to CloudWatch Logs with whatever credentials are present.
     */
    static java.util.function.Consumer<String> warnSink = TelemetryDataProcessor::warn;

    /** Written to both this app's log group and {@code /cms/flink/application-logs}. */
    private static void warn(String message) {
        LOG.warn(message);
        CW.warn("%s", message);
        CW.flush();
    }

    private static String sampleVehicleId(String json) {
        if (json == null) return null;
        Matcher m = VEHICLE_ID.matcher(json);
        return m.find() ? m.group(1) : null;
    }

    /**
     * WARN lines for frames dropped because their campaign is unknown: one the first time each
     * name is seen, then one each time that name's count reaches a power of two, so a name dropped
     * all day costs ~17 lines, not one per frame. Counts reset when the task restarts. At most
     * {@link #MAX_NAMES} names are tracked; later names are counted together under one entry and
     * logged once. Names and vehicle ids come from vehicle frames, so they are cut to a length and
     * stripped of control characters before they are logged. One instance per subtask: Flink calls
     * {@code filter} from a single thread, so the map needs no locking.
     */
    static final class UnknownCampaignReport {
        static final int MAX_NAMES = 100;
        static final String OTHER_NAMES = "(other names)";
        static final String NOT_A_STRING = "(not a string)";

        private final java.util.function.Consumer<String> sink;
        private final Map<String, long[]> counts = new HashMap<>();

        UnknownCampaignReport(java.util.function.Consumer<String> sink) {
            this.sink = sink;
        }

        void dropped(String campaignSyncId, String vehicleId) {
            String name = campaignSyncId == null ? NOT_A_STRING : printable(campaignSyncId, 120);
            long[] count = counts.get(name);
            if (count == null) {
                if (counts.size() >= MAX_NAMES) {
                    name = OTHER_NAMES;
                    count = counts.get(name);
                }
                if (count == null) {
                    count = new long[1];
                    counts.put(name, count);
                }
            }
            long n = ++count[0];
            if (n == 1) {
                if (OTHER_NAMES.equals(name)) {
                    sink.accept("Unknown campaigns: more than " + MAX_NAMES + " names dropped from the"
                            + " telemetry table; later names are counted together without a line each");
                } else {
                    sink.accept("Unknown campaign '" + name + "' dropped from the telemetry table (first"
                            + " frame; vehicle " + printable(vehicleId, 40) + "). Its frames get no telemetry-table"
                            + " row (the router still sends them to the trip, safety and maintenance topics): add"
                            + " its prefix to TELEMETRY_TABLE_CAMPAIGN_PREFIXES in TelemetryDataProcessor.java and"
                            + " services/data_processing/lambda/campaign_names.py, or rename the campaign. Metric "
                            + UNKNOWN_CAMPAIGN_METRIC + ".");
                }
            } else if ((n & (n - 1)) == 0) {
                sink.accept("Unknown campaign '" + name + "' has had " + n + " frames dropped from the"
                        + " telemetry table");
            }
        }

        long count(String name) {
            long[] c = counts.get(name);
            return c == null ? 0 : c[0];
        }

        int names() {
            return counts.size();
        }

        static String printable(String s, int max) {
            if (s == null) return "-";
            StringBuilder b = new StringBuilder(Math.min(s.length(), max) + 3);
            for (int i = 0; i < s.length() && b.length() < max; i++) {
                char c = s.charAt(i);
                b.append(c >= 0x20 && c < 0x7f ? c : '?');
            }
            if (s.length() > max) b.append("...");
            return b.toString();
        }
    }

    /**
     * The optional app property {@code TELEMETRY_TTL_DAYS}: how long a telemetry row lives after it
     * is written (issue {@code 2026-12-09-telemetry-table-no-ttl}). Absent: the sink's
     * {@link com.cms.telemetry.sink.DynamoDBTelemetrySink#DEFAULT_TTL_DAYS}. Anything but a base-10
     * integer in [1, 3650] stops the job at start, so a typo can't ship rows that never expire.
     */
    static int parseTtlDays(String raw) {
        if (raw == null) return com.cms.telemetry.sink.DynamoDBTelemetrySink.DEFAULT_TTL_DAYS;
        String trimmed = raw.trim();
        int v;
        try {
            v = Integer.parseInt(trimmed, 10);
        } catch (NumberFormatException e) {
            throw new IllegalArgumentException("TELEMETRY_TTL_DAYS must be an integer number of days in [1, 3650], got '"
                    + UnknownCampaignReport.printable(raw, 20) + "'");
        }
        if (v < 1 || v > 3650) {
            throw new IllegalArgumentException("TELEMETRY_TTL_DAYS must be in [1, 3650], got " + v);
        }
        return v;
    }

    /** The job's sink, from the app properties: table, Redis endpoint and retention ({@link #parseTtlDays}). */
    static com.cms.telemetry.sink.DynamoDBTelemetrySink buildSink(ParameterTool params) {
        return new com.cms.telemetry.sink.DynamoDBTelemetrySink(
                params.get("TABLE_NAME", "cms-dev-storage-telemetry"),
                params.get("REDIS_ENDPOINT", ""),
                null,
                parseTtlDays(params.has("TELEMETRY_TTL_DAYS") ? params.get("TELEMETRY_TTL_DAYS") : null));
    }

    private static ParameterTool loadParams(String[] args, StreamExecutionEnvironment env) throws IOException {
        if (env instanceof LocalStreamEnvironment) return ParameterTool.fromArgs(args);
        Map<String, Properties> props = KinesisAnalyticsRuntime.getApplicationProperties();
        Properties p = props.get("consumer.config.0");
        if (p == null) throw new RuntimeException("consumer.config.0 not found");
        Map<String, String> map = new HashMap<>();
        p.forEach((k, v) -> map.put((String) k, (String) v));
        return ParameterTool.fromMap(map);
    }
}
