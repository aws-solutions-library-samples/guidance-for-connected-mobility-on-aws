// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.amazonaws.services.kinesisanalytics.runtime.KinesisAnalyticsRuntime;
import com.cms.telemetry.KafkaConfig;
import org.apache.flink.api.common.eventtime.WatermarkStrategy;
import org.apache.flink.api.java.utils.ParameterTool;
import org.apache.flink.connector.kafka.source.KafkaSource;
import org.apache.flink.streaming.api.datastream.DataStream;
import org.apache.flink.streaming.api.environment.LocalStreamEnvironment;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.io.IOException;
import java.util.HashMap;
import java.util.Map;
import java.util.Properties;

/**
 * Flink job entry point for the CriticalEventEngine (spec D1, T3.1).
 * Job graph: {@link CriticalEventSource#build} (uid {@link CriticalEventEngine#UID_SOURCE})
 * → filter(vehicleId missing) → keyBy({@link CriticalEventEngine#VEHICLE_ID})
 * → process(new {@link CriticalEventEngine}) (uid {@link CriticalEventEngine#UID_ENGINE}).
 *
 * <p>Config is read from Kinesis Analytics Runtime property group {@code consumer.config.0}
 * (the same pattern as {@code FWTelemetryProcessor}). Required keys: {@code EPISODES_TABLE},
 * {@code RULES_TABLE}, {@code SIGNAL_CATALOG_TABLE}, {@code TABLE_NAME}, {@code aws.region},
 * {@code bootstrap.servers}, {@code group.id}. A missing required key fails the job at start
 * with a message naming the key. Stage 2 keys {@code MODEL_MANIFEST_TABLE}, {@code GEOFENCES_TABLE} and
 * {@code FLEET_LOCATIONS_TABLE} default to {@code cms-<stage>-model-manifest},
 * {@code cms-<stage>-storage-geofences} and {@code cms-<stage>-storage-fleet-locations}, with the
 * {@code cms-<stage>} prefix taken from {@code TABLE_NAME} ({@code cms-<stage>-storage-vehicles}); when
 * {@code TABLE_NAME} has another shape they are required.
 *
 * <p>Config parsing is in the pure static method {@link #parseConfig(ParameterTool)} so it is
 * unit-testable without Flink or AWS.
 */
public final class CriticalEventEngineJob {
    private static final Logger LOG = LoggerFactory.getLogger(CriticalEventEngineJob.class);

    private CriticalEventEngineJob() {}

    /** Config parsed from properties; pure data, unit-testable. */
    public static final class Config {
        public final String episodesTable;
        public final String rulesTable;
        public final String signalCatalogTable;
        public final String vehiclesTable;
        public final String region;
        public final String bootstrapServers;
        public final String groupId;
        /** Stage 2: model manifest table for {@link PowertrainLookup}. */
        public final String modelManifestTable;
        /** Stage 2: geofences and fleet-locations tables for {@link KnownPlaceLookup}. */
        public final String geofencesTable;
        public final String fleetLocationsTable;

        public Config(String episodesTable, String rulesTable, String signalCatalogTable,
                      String vehiclesTable, String region, String bootstrapServers, String groupId) {
            this(episodesTable, rulesTable, signalCatalogTable, vehiclesTable, region, bootstrapServers, groupId,
                 stageTable(vehiclesTable, "model-manifest"),
                 stageTable(vehiclesTable, "storage-geofences"),
                 stageTable(vehiclesTable, "storage-fleet-locations"));
        }

        public Config(String episodesTable, String rulesTable, String signalCatalogTable,
                      String vehiclesTable, String region, String bootstrapServers, String groupId,
                      String modelManifestTable, String geofencesTable, String fleetLocationsTable) {
            this.episodesTable      = episodesTable;
            this.rulesTable         = rulesTable;
            this.signalCatalogTable = signalCatalogTable;
            this.vehiclesTable      = vehiclesTable;
            this.region             = region;
            this.bootstrapServers   = bootstrapServers;
            this.groupId            = groupId;
            this.modelManifestTable  = modelManifestTable;
            this.geofencesTable      = geofencesTable;
            this.fleetLocationsTable = fleetLocationsTable;
        }
    }

    /**
     * Parse job config from a ParameterTool; throws {@link IllegalStateException} naming the
     * first missing required property (fail-fast, no silent defaults).
     */
    public static Config parseConfig(ParameterTool params) {
        String episodesTable      = require(params, "EPISODES_TABLE");
        String rulesTable         = require(params, "RULES_TABLE");
        String signalCatalogTable = require(params, "SIGNAL_CATALOG_TABLE");
        String vehiclesTable      = require(params, "TABLE_NAME");
        String region             = params.get("aws.region", "us-east-1");
        String bootstrapServers   = params.get("bootstrap.servers", "localhost:9092");
        String groupId            = params.get("group.id", CriticalEventSource.DEFAULT_GROUP_ID);
        String modelManifestTable  = stage2Table(params, "MODEL_MANIFEST_TABLE", vehiclesTable, "model-manifest");
        String geofencesTable      = stage2Table(params, "GEOFENCES_TABLE", vehiclesTable, "storage-geofences");
        String fleetLocationsTable = stage2Table(params, "FLEET_LOCATIONS_TABLE", vehiclesTable,
                                                 "storage-fleet-locations");
        return new Config(episodesTable, rulesTable, signalCatalogTable,
                          vehiclesTable, region, bootstrapServers, groupId,
                          modelManifestTable, geofencesTable, fleetLocationsTable);
    }

    static final String VEHICLES_TABLE_SUFFIX = "-storage-vehicles";

    /** {@code cms-<stage>-<suffix>} from {@code cms-<stage>-storage-vehicles}; null for another shape. */
    static String stageTable(String vehiclesTable, String suffix) {
        if (vehiclesTable == null || !vehiclesTable.endsWith(VEHICLES_TABLE_SUFFIX)
                || vehiclesTable.length() == VEHICLES_TABLE_SUFFIX.length()) return null;
        return vehiclesTable.substring(0, vehiclesTable.length() - VEHICLES_TABLE_SUFFIX.length()) + "-" + suffix;
    }

    private static String stage2Table(ParameterTool params, String key, String vehiclesTable, String suffix) {
        String v = params.get(key);
        if (v != null && !v.trim().isEmpty()) return v.trim();
        String derived = stageTable(vehiclesTable, suffix);
        if (derived == null) return require(params, key); // throws naming the key
        return derived;
    }

    /** Entry point wired from {@code CriticalEventEngine.execute} and {@code UniversalProcessor}. */
    public static void run(String[] args) throws Exception {
        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        ParameterTool params = loadParams(args, env);
        Config cfg = parseConfig(params);

        LOG.info("CriticalEventEngineJob starting: episodes={} rules={} catalog={} vehicles={} region={}",
                cfg.episodesTable, cfg.rulesTable, cfg.signalCatalogTable, cfg.vehiclesTable, cfg.region);

        Properties kafkaProps = new Properties();
        kafkaProps.setProperty("bootstrap.servers", cfg.bootstrapServers);
        String proto = params.get("security.protocol", "");
        if (!proto.isEmpty()) {
            kafkaProps.setProperty("security.protocol", proto);
            kafkaProps.setProperty("sasl.mechanism",
                    params.get("sasl.mechanism", "AWS_MSK_IAM"));
            kafkaProps.setProperty("sasl.jaas.config",
                    params.get("sasl.jaas.config", "software.amazon.msk.auth.iam.IAMLoginModule required;"));
            kafkaProps.setProperty("sasl.client.callback.handler.class",
                    params.get("sasl.client.callback.handler.class",
                            "software.amazon.msk.auth.iam.IAMClientCallbackHandler"));
        }

        KafkaSource<String> source = CriticalEventSource.build(
                cfg.bootstrapServers, cfg.groupId, KafkaConfig.withReconnect(kafkaProps));

        EventRuleSource ruleSource = new EventRuleSource(
                cfg.rulesTable, cfg.signalCatalogTable, EventRuleSource.dynamoScanner(cfg.region));

        EpisodeStore.Factory storeFactory = DynamoEpisodeStore.factory(cfg.episodesTable, cfg.region);
        PowertrainLookup powertrainLookup =
                new PowertrainLookup(cfg.vehiclesTable, cfg.modelManifestTable, cfg.region);
        KnownPlaceLookup knownPlaceLookup = new KnownPlaceLookup(
                cfg.vehiclesTable, cfg.geofencesTable, cfg.fleetLocationsTable, cfg.region);
        // Geofencing D8 (T4.1c): owner_or_fleet → owner/fleet from the vehicles row's attributes.fleetType
        // (GetItem on TABLE_NAME, the same grant as the fuel/fleet reads).
        FleetTypeLookup fleetTypeLookup = new FleetTypeLookup(cfg.vehiclesTable, cfg.region);
        LOG.info("CriticalEventEngineJob stage 2: modelManifest={} geofences={} fleetLocations={}",
                cfg.modelManifestTable, cfg.geofencesTable, cfg.fleetLocationsTable);
        // Geofencing (D3, D5, T4.1b): FenceSource re-reads the rules table's family: geofence rows (bounds and the
        // per-type enabled switch) on every fence scan, so rows seeded after the job starts take effect within one
        // scan. A failed or empty read refuses the load (fence coverage NOT_RECEIVED, FenceSourceStale), never a
        // partial fence list.
        com.cms.telemetry.criticalevents.geofence.FenceSource fenceSource =
                com.cms.telemetry.criticalevents.geofence.FenceSource.reloadingBounds(cfg.geofencesTable,
                        com.cms.telemetry.criticalevents.geofence.FenceSource.dynamoScanner(cfg.region),
                        cfg.rulesTable);

        DataStream<String> stream = env.fromSource(
                source, WatermarkStrategy.noWatermarks(), "Critical Event Source")
                .uid(CriticalEventEngine.UID_SOURCE);

        stream.filter(record -> {
            // drop records missing vehicleId (counted/logged by the engine's metric if needed)
            if (record == null) return false;
            try {
                com.fasterxml.jackson.databind.JsonNode n =
                        new com.fasterxml.jackson.databind.ObjectMapper().readTree(record);
                com.fasterxml.jackson.databind.JsonNode v = n.get("vehicleId");
                boolean ok = v != null && !v.isNull() && v.isTextual() && !v.asText().isEmpty();
                if (!ok) LOG.debug("CriticalEventEngineJob: dropping record without vehicleId");
                return ok;
            } catch (Exception e) {
                LOG.debug("CriticalEventEngineJob: dropping non-JSON record: {}", e.getMessage());
                return false;
            }
        }).name("Filter missing vehicleId")
          .keyBy(CriticalEventEngine.VEHICLE_ID)
          .process(new CriticalEventEngine(ruleSource, storeFactory, powertrainLookup.asSource(), knownPlaceLookup,
                  fenceSource, fleetTypeLookup))
          .uid(CriticalEventEngine.UID_ENGINE)
          .name("Critical Event Engine");

        env.execute("Critical Event Engine");
    }

    // ── helpers ───────────────────────────────────────────────────────────────

    private static ParameterTool loadParams(String[] args, StreamExecutionEnvironment env) throws IOException {
        if (env instanceof LocalStreamEnvironment) return ParameterTool.fromArgs(args);
        Map<String, Properties> props = KinesisAnalyticsRuntime.getApplicationProperties();
        Properties p = props.get("consumer.config.0");
        if (p == null) throw new RuntimeException("consumer.config.0 not found");
        Map<String, String> map = new HashMap<>();
        p.forEach((k, v) -> map.put((String) k, (String) v));
        return ParameterTool.fromMap(map);
    }

    private static String require(ParameterTool params, String key) {
        String v = params.get(key);
        if (v == null || v.trim().isEmpty())
            throw new IllegalStateException(
                    "Required property '" + key + "' is missing or blank. " +
                    "Set it in the Kinesis Analytics application properties (consumer.config.0).");
        return v;
    }
}
