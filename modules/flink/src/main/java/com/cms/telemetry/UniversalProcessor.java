package com.cms.telemetry;

import com.amazonaws.services.kinesisanalytics.runtime.KinesisAnalyticsRuntime;
import org.apache.flink.api.java.utils.ParameterTool;

import com.cms.telemetry.ota.OtaStatusProcessor;
import com.cms.telemetry.ota.OtaSyncProcessor;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.Properties;

/**
 * Universal Processor - Main entry point for all CMS telemetry processors.
 * Routes to specific processors based on PROCESSOR_TYPE environment variable.
 */
public class UniversalProcessor {
    private static final Logger LOG = LoggerFactory.getLogger(UniversalProcessor.class);

    public static void main(String[] args) throws Exception {
        // Enhanced logging for visibility
        LOG.error("=== UNIVERSAL PROCESSOR STARTING (ERROR LEVEL) ===");
        LOG.warn("=== UNIVERSAL PROCESSOR STARTING (WARN LEVEL) ===");
        LOG.info("=== UNIVERSAL PROCESSOR STARTING ===");
        
        System.out.println("=== UNIVERSAL PROCESSOR STARTING ===");

        // Get application properties
        Map<String, Properties> applicationProperties;
        if (args.length > 0) {
            ParameterTool params = ParameterTool.fromArgs(args);
            applicationProperties = KinesisAnalyticsRuntime.getApplicationProperties();
        } else {
            applicationProperties = KinesisAnalyticsRuntime.getApplicationProperties();
        }

        Properties consumerConfig = applicationProperties.get("consumer.config.0");
        if (consumerConfig == null) {
            throw new RuntimeException("Consumer configuration not found");
        }

        // Get processor type from environment
        String processorType = consumerConfig.getProperty("PROCESSOR_TYPE", "EventDrivenTelemetryProcessor");
        LOG.info("✅ Found PROCESSOR_TYPE: {}", processorType);
        System.out.println("✅ Found PROCESSOR_TYPE: " + processorType);

        // Log all available properties for debugging
        LOG.info("Available properties: {}", consumerConfig.stringPropertyNames());
        for (String key : consumerConfig.stringPropertyNames()) {
            if (!key.toLowerCase().contains("password") && !key.toLowerCase().contains("secret")) {
                LOG.info("Property: {} = {}", key, consumerConfig.getProperty(key));
            }
        }

        LOG.info("Processor Type: {}", processorType);
        System.out.println("Processor Type: " + processorType);

        // Route to appropriate processor based on type
        LOG.info("🔧 Routing to {}...", processorType);
        System.out.println("🔧 Routing to " + processorType + "...");
        route(processorType).run(args);
    }

    /** A processor's entry point ({@code main} or {@code execute}). */
    @FunctionalInterface
    interface Entry {
        void run(String[] args) throws Exception;
    }

    /** Every PROCESSOR_TYPE this jar starts, in the order of {@link #route}. */
    static final List<String> PROCESSOR_TYPES = Collections.unmodifiableList(Arrays.asList(
            "EventDrivenTelemetryProcessor", "TelemetryDataProcessor", "TripProcessor", "SafetyProcessor",
            "MaintenanceProcessor", "OEMTelemetryProcessor", "FWTelemetryProcessor", "SimulatorPreprocessor",
            "CampaignSyncProcessor", "CriticalEventEngine", "OtaSyncProcessor",
            "OtaStatusProcessor"));

    /**
     * The entry point for {@code processorType}. Package-private so UniversalProcessorRouteTest can check the
     * dispatch without Managed Flink's application properties. Unknown types throw IllegalArgumentException.
     */
    static Entry route(String processorType) {
        switch (processorType) {
            case "EventDrivenTelemetryProcessor":
                return EventDrivenTelemetryProcessor::execute;
            case "TelemetryDataProcessor":
                return TelemetryDataProcessor::main;
            case "TripProcessor":
                return TripProcessor::main;
            case "SafetyProcessor":
                return SafetyProcessor::main;
            case "MaintenanceProcessor":
                return MaintenanceProcessor::main;
            case "OEMTelemetryProcessor":
                return OEMTelemetryProcessor::main;
            case "FWTelemetryProcessor":
                return FWTelemetryProcessor::execute;
            case "SimulatorPreprocessor":
                return SimulatorPreprocessor::execute;
            case "CampaignSyncProcessor":
                return CampaignSyncProcessor::main;
            case "CriticalEventEngine":
                return com.cms.telemetry.criticalevents.CriticalEventEngine::execute;
            case "OtaSyncProcessor":
                return OtaSyncProcessor::main;
            case "OtaStatusProcessor":
                return OtaStatusProcessor::main;
            default:
                String errorMsg = "❌ Unknown processor type: " + processorType
                        + ". Valid types: " + String.join(", ", PROCESSOR_TYPES);
                LOG.error(errorMsg);
                System.err.println(errorMsg);
                throw new IllegalArgumentException(errorMsg);
        }
    }
}
