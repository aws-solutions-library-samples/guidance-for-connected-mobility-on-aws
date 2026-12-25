// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import org.apache.flink.api.java.utils.ParameterTool;

/**
 * Feature-gate settings for the deployed FWE agent build (spec D12,
 * 2026-12-02-fwe-campaign-expressiveness).
 *
 * <p>All three feature booleans default to {@code false}.  They are switched to
 * {@code true} in Design E steps 5 and 6, once the corresponding FWE build flag
 * is live on staging.
 *
 * <p>The two byte caps and the TTL cap are read from application properties ({@link #fromParams}); the three- and
 * five-argument constructors use the defaults in {@code fwe_agent.json} (100 MB / 500 MB / 30 days), pinned by
 * {@code AgentFeaturesTest}. A missing TTL property gives 0, which refuses every partition TTL (Group 8T).
 */
public final class AgentFeatures implements java.io.Serializable {

    // CampaignSyncSink holds an instance and Flink serializes the sink into the job graph (addSink runs the
    // ClosureCleaner's serializability check), so this class must be Serializable: the 2026-12-05 deploy failed with
    // "AgentFeatures is not serializable" (issues/2026-12-05-campaign-sync-agent-features-not-serializable).
    private static final long serialVersionUID = 1L;

    // ── Feature flags ─────────────────────────────────────────────────────────

    /** True when the agent is built with {@code --with-custom-function-examples}. */
    public final boolean customFunctionExamples;

    /** True when the agent config declares a {@code namedSignalInterface} (F20). */
    public final boolean namedSignalInterface;

    /** True when the agent supports store-and-forward (2e + 2b late-upload on main). */
    public final boolean storeAndForward;

    // ── Stage-4 feature flags (spec 2026-12-02-fwe-edge-interfaces D3–D5, D9) ──

    /** True when the agent supports OBD signal collection (signal IDs 1000–1255 and 2000–6095, spec 2026-12-07-vss-6-1-signal-alignment D9). */
    public final boolean obdPids;

    /** True when the agent supports SOME/IP collection (signal IDs 1300–1346). */
    public final boolean someipCollection;

    /** True when the agent supports UDS DTC fetch (signalsToFetch / DTC_QUERY). */
    public final boolean udsDtcFetch;

    /** True when condition-based fetch trigger (conditionBased) is supported. */
    public final boolean conditionBasedFetch;

    /** True when diagnosticsMode SEND_ACTIVE_DTCS is supported. */
    public final boolean includeActiveDtcs;

    /**
     * True when the agent is built with MicroPython and the campaign-scripts bucket is wired
     * ({@code custom_function('python', ...)}, spec 2026-12-23-fwe-python-custom-functions D4).
     */
    public final boolean pythonCustomFunctions;

    // ── Byte-cap fields (readable by T5.1 from application properties) ────────

    /** Per-partition storage cap in bytes (default 100 MiB = 104,857,600). */
    public final long maxPartitionBytes;

    /** Per-car total storage cap in bytes (default 500 MiB = 524,288,000). */
    public final long maxCarBytes;

    // ── TTL cap field (TT.2) ──────────────────────────────────────────────────

    /**
     * Maximum store-and-forward TTL in seconds (default 30 days = 2,592,000).
     * Zero means "not configured" (fail closed: every TTL is refused).
     */
    public final long maxTimeToLiveSeconds;

    // ── Sample-buffer cap field (T8.3) ────────────────────────────────────────

    /**
     * Default per-signal sample buffer cap (matches {@code limits.cms_sample_buffer_cap}
     * in {@code fwe_collection_profiles.yaml}).  Pinned by
     * {@code AgentFeaturesTest.defaultConstant_matchesFweCollectionProfilesYaml}.
     */
    public static final int DEFAULT_SAMPLE_BUFFER_CAP = 3_000;

    /**
     * Maximum {@code maxSampleCount} a signal option may request (spec D7).
     * Default is {@link #DEFAULT_SAMPLE_BUFFER_CAP}; overridden at startup via
     * the {@code fwe.sample_buffer_cap} application property.
     */
    public final int sampleBufferCap;

    // ── Constructors ──────────────────────────────────────────────────────────

    /**
     * Primary constructor with spec D12 default byte caps and TTL cap (30 days).
     * All stage-4 feature flags default to {@code false}.
     */
    public AgentFeatures(boolean customFunctionExamples,
                         boolean namedSignalInterface,
                         boolean storeAndForward) {
        this(customFunctionExamples, namedSignalInterface, storeAndForward,
             104_857_600L, 524_288_000L);
    }

    /**
     * Five-argument constructor used by T5.1; TTL cap defaults to 30 days.
     * All stage-4 feature flags default to {@code false}.
     */
    public AgentFeatures(boolean customFunctionExamples,
                         boolean namedSignalInterface,
                         boolean storeAndForward,
                         long maxPartitionBytes,
                         long maxCarBytes) {
        this(customFunctionExamples, namedSignalInterface, storeAndForward,
             maxPartitionBytes, maxCarBytes, 2_592_000L);
    }

    /**
     * Full six-argument constructor used by TT.2 to inject all caps.
     * All stage-4 feature flags default to {@code false}.
     */
    public AgentFeatures(boolean customFunctionExamples,
                         boolean namedSignalInterface,
                         boolean storeAndForward,
                         long maxPartitionBytes,
                         long maxCarBytes,
                         long maxTimeToLiveSeconds) {
        this(customFunctionExamples, namedSignalInterface, storeAndForward,
             maxPartitionBytes, maxCarBytes, maxTimeToLiveSeconds, DEFAULT_SAMPLE_BUFFER_CAP);
    }

    /**
     * Full seven-argument constructor used by T8.3.
     * All stage-4 feature flags default to {@code false}.
     */
    public AgentFeatures(boolean customFunctionExamples,
                         boolean namedSignalInterface,
                         boolean storeAndForward,
                         long maxPartitionBytes,
                         long maxCarBytes,
                         long maxTimeToLiveSeconds,
                         int sampleBufferCap) {
        this(customFunctionExamples, namedSignalInterface, storeAndForward,
             maxPartitionBytes, maxCarBytes, maxTimeToLiveSeconds, sampleBufferCap,
             false, false, false, false, false);
    }

    /**
     * Full twelve-argument constructor including all stage-4 feature flags
     * (spec 2026-12-02-fwe-edge-interfaces D3–D5, D9).
     */
    public AgentFeatures(boolean customFunctionExamples,
                         boolean namedSignalInterface,
                         boolean storeAndForward,
                         long maxPartitionBytes,
                         long maxCarBytes,
                         long maxTimeToLiveSeconds,
                         int sampleBufferCap,
                         boolean obdPids,
                         boolean someipCollection,
                         boolean udsDtcFetch,
                         boolean conditionBasedFetch,
                         boolean includeActiveDtcs) {
        this(customFunctionExamples, namedSignalInterface, storeAndForward,
             maxPartitionBytes, maxCarBytes, maxTimeToLiveSeconds, sampleBufferCap,
             obdPids, someipCollection, udsDtcFetch, conditionBasedFetch, includeActiveDtcs,
             false);
    }

    /**
     * Thirteen-argument constructor adding {@code pythonCustomFunctions}
     * (spec 2026-12-23-fwe-python-custom-functions D4).
     */
    public AgentFeatures(boolean customFunctionExamples,
                         boolean namedSignalInterface,
                         boolean storeAndForward,
                         long maxPartitionBytes,
                         long maxCarBytes,
                         long maxTimeToLiveSeconds,
                         int sampleBufferCap,
                         boolean obdPids,
                         boolean someipCollection,
                         boolean udsDtcFetch,
                         boolean conditionBasedFetch,
                         boolean includeActiveDtcs,
                         boolean pythonCustomFunctions) {
        this.customFunctionExamples  = customFunctionExamples;
        this.namedSignalInterface    = namedSignalInterface;
        this.storeAndForward         = storeAndForward;
        this.maxPartitionBytes       = maxPartitionBytes;
        this.maxCarBytes             = maxCarBytes;
        this.maxTimeToLiveSeconds    = maxTimeToLiveSeconds;
        this.sampleBufferCap         = sampleBufferCap;
        this.obdPids                 = obdPids;
        this.someipCollection        = someipCollection;
        this.udsDtcFetch             = udsDtcFetch;
        this.conditionBasedFetch     = conditionBasedFetch;
        this.includeActiveDtcs       = includeActiveDtcs;
        this.pythonCustomFunctions   = pythonCustomFunctions;
    }

    /**
     * All features off. Stage-4 feature flags are all {@code false}.
     * The backward-compat 2-arg {@link CampaignSchemeValidator#validate} overload uses
     * {@link #CMS_BASELINE}, NOT this constant.  {@code ALL_OFF} is kept for tests that
     * explicitly verify that every gate is off.
     */
    public static final AgentFeatures ALL_OFF = new AgentFeatures(false, false, false);

    /**
     * CMS deployed baseline: every flag off except {@code udsDtcFetch=true}.
     * Used by the 2-arg backward-compat {@link CampaignSchemeValidator#validate} overload
     * so stage-1 fetch rows pass through {@code validateFetchEntryS4} unchanged (the stage-1
     * rows were written when {@code uds_dtc_fetch} was already enabled in production).
     */
    public static final AgentFeatures CMS_BASELINE = new AgentFeatures(
            false, false, false,
            104_857_600L, 524_288_000L, 2_592_000L, DEFAULT_SAMPLE_BUFFER_CAP,
            false, false, true, false, false);

    // ── Static factory ────────────────────────────────────────────────────────

    /**
     * Reads the six application properties from a {@link ParameterTool}.
     *
     * <p>Boolean properties: exactly {@code "true"} = on; missing or anything else = off.
     * Byte-cap properties: missing = spec D12 defaults; non-numeric = throws at startup.
     * TTL cap: missing = 0 (fail closed: every TTL refused); non-numeric = throws at startup.
     *
     * @param params application properties from {@code consumer.config.0}
     * @return configured AgentFeatures
     * @throws NumberFormatException if a cap property is present but non-numeric
     */
    // T5.1b — MUTANT: if "false" is parsed as on, test_false_gives_off catches it
    public static AgentFeatures fromParams(ParameterTool params) {
        boolean customFunctionExamples = "true".equals(params.get("fwe.feature.custom_function_examples"));
        boolean namedSignalInterface   = "true".equals(params.get("fwe.feature.named_signal_interface"));
        boolean storeAndForward        = "true".equals(params.get("fwe.feature.store_and_forward"));
        // Stage-4 features (spec 2026-12-02-fwe-edge-interfaces)
        boolean obdPids            = "true".equals(params.get("fwe.feature.obd_pids"));
        boolean someipCollection   = "true".equals(params.get("fwe.feature.someip_collection"));
        boolean udsDtcFetch        = "true".equals(params.get("fwe.feature.uds_dtc_fetch"));
        boolean conditionBasedFetch= "true".equals(params.get("fwe.feature.condition_based_fetch"));
        boolean includeActiveDtcs  = "true".equals(params.get("fwe.feature.include_active_dtcs"));
        boolean pythonCustomFunctions = "true".equals(params.get("fwe.feature.python_custom_functions"));
        String maxPartBytesStr = params.get("fwe.snf.max_partition_bytes");
        String maxCarBytesStr  = params.get("fwe.snf.max_car_bytes");
        // TT.2: missing → 0 (fail closed: every TTL refused when property is absent)
        String maxTtlStr = params.get("fwe.snf.max_time_to_live_seconds");
        long maxTimeToLiveSeconds = maxTtlStr != null
                ? Long.parseLong(maxTtlStr)   // non-numeric → NumberFormatException at startup
                : 0L;
        long maxPartitionBytes = maxPartBytesStr != null
                ? Long.parseLong(maxPartBytesStr)   // non-numeric → NumberFormatException at startup
                : 104_857_600L;
        long maxCarBytes = maxCarBytesStr != null
                ? Long.parseLong(maxCarBytesStr)
                : 524_288_000L;
        // T8.3: missing → DEFAULT_SAMPLE_BUFFER_CAP (3000); non-numeric → NumberFormatException at startup
        String sampleBufferCapStr = params.get("fwe.sample_buffer_cap");
        int sampleBufferCap = sampleBufferCapStr != null
                ? Integer.parseInt(sampleBufferCapStr)   // non-numeric → NumberFormatException at startup
                : DEFAULT_SAMPLE_BUFFER_CAP;
        return new AgentFeatures(customFunctionExamples, namedSignalInterface, storeAndForward,
                                 maxPartitionBytes, maxCarBytes, maxTimeToLiveSeconds, sampleBufferCap,
                                 obdPids, someipCollection, udsDtcFetch, conditionBasedFetch, includeActiveDtcs,
                                 pythonCustomFunctions);
    }
}
