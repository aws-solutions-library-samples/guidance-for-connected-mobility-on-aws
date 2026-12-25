package com.cms.telemetry;

import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.math.BigDecimal;
import java.util.*;
import java.util.regex.Pattern;

/**
 * Validates a DynamoDB campaign row against the rules from specs
 * 2026-12-01-fwe-campaign-sync-correctness (stage 1) and
 * 2026-12-02-fwe-campaign-expressiveness §D2, D4, D11, D12 (stage 2a T3.2).
 *
 * <p>The two-argument {@link #validate(Map, Set)} overload is kept for backward
 * compatibility and delegates to the four-argument overload with empty string-ID
 * set and all features off.
 *
 * <p>The four-argument {@link #validate(Map, Set, Set, AgentFeatures)} overload
 * adds: option validation (D4), partition/S&F validation (D11), agent feature
 * gates (D12), and string-signal refusal in conditions.
 */
public final class CampaignSchemeValidator {

    // ── Error codes ──────────────────────────────────────────────────────────

    public static final String TYPE_MISSING              = "TYPE_MISSING";
    public static final String TYPE_UNKNOWN              = "TYPE_UNKNOWN";
    public static final String SCHEME_FIELD_UNKNOWN      = "SCHEME_FIELD_UNKNOWN";
    public static final String FWE_OPTION_UNSUPPORTED    = "FWE_OPTION_UNSUPPORTED";
    /** FWE proto name used at collectionScheme level; use the FleetWise field name. */
    public static final String OPTION_RENAMED            = "OPTION_RENAMED";
    /** FleetWise D4 name placed at the content top level instead of inside collectionScheme. */
    public static final String OPTION_PLACEMENT          = "OPTION_PLACEMENT";
    /** postTriggerCollectionDuration is only valid for CONDITION_BASED. */
    public static final String OPTION_NOT_FOR_TIME_BASED = "OPTION_NOT_FOR_TIME_BASED";
    /** An option value is out of range or of the wrong type. */
    public static final String OPTION_VALUE              = "OPTION_VALUE";
    /** A signalOptions key is not in signalsToCollect. */
    public static final String SIGNAL_OPTION_NOT_COLLECTED = "SIGNAL_OPTION_NOT_COLLECTED";
    public static final String PERIOD_MISSING            = "PERIOD_MISSING";
    public static final String PERIOD_NOT_INTEGER        = "PERIOD_NOT_INTEGER";
    public static final String PERIOD_RANGE              = "PERIOD_RANGE";
    public static final String CONDITION_MISSING         = "CONDITION_MISSING";
    public static final String CONDITION_SYNTAX          = "CONDITION_SYNTAX";
    /** Retired in stage 2a: compound conditions are now accepted. */
    public static final String CONDITION_COMPOUND        = "CONDITION_COMPOUND";
    public static final String SIGNAL_ID_RANGE           = "SIGNAL_ID_RANGE";
    public static final String SIGNALS_EMPTY             = "SIGNALS_EMPTY";
    public static final String SIGNAL_NOT_INTEGER        = "SIGNAL_NOT_INTEGER";
    /** Duplicates are now a warning (duplicateSignals), not a refusal. */
    public static final String SIGNAL_DUPLICATE          = "SIGNAL_DUPLICATE";
    /** No collected signal is decodable by the car's manifest (per-model routing, D5 rule 3). */
    public static final String NO_DECODABLE_SIGNALS      = "NO_DECODABLE_SIGNALS";
    public static final String CONDITION_SIGNAL_UNDECODABLE = "CONDITION_SIGNAL_UNDECODABLE";
    /**
     * Removed in stage 2a: the builder (D3) adds condition-only signals automatically.
     * Kept as a constant because other code may reference it.
     */
    public static final String CONDITION_SIGNAL_NOT_COLLECTED = "CONDITION_SIGNAL_NOT_COLLECTED";
    public static final String TRIGGER_MODE              = "TRIGGER_MODE";
    public static final String MIN_INTERVAL_RANGE        = "MIN_INTERVAL_RANGE";
    public static final String MIN_INTERVAL_NOT_INTEGER  = "MIN_INTERVAL_NOT_INTEGER";
    public static final String NAME_TOO_LONG             = "NAME_TOO_LONG";
    /** Longest campaign name (keeps name@hash12 under 200-char sink bound); = campaign_names.MAX_NAME_LENGTH. */
    public static final int MAX_NAME_LENGTH              = 128;
    public static final String FETCH_ENTRY_INVALID       = "FETCH_ENTRY_INVALID";
    public static final String CONDITION_VALUE_RANGE     = "CONDITION_VALUE_RANGE";
    public static final String FETCH_SIGNAL_UNDECODABLE  = "FETCH_SIGNAL_UNDECODABLE";
    public static final String NAME_HAS_AT               = "NAME_HAS_AT";
    /** An unknown key inside a signalOptions entry. */
    public static final String OPTION_UNKNOWN             = "OPTION_UNKNOWN";
    // Feature-gate codes
    public static final String FEATURE_CUSTOM_FUNCTION   = "FEATURE_CUSTOM_FUNCTION";
    /** custom_function('python', ...) used while python_custom_functions is off (spec p481 D4). */
    public static final String FEATURE_PYTHON_FUNCTION   = "FEATURE_PYTHON_FUNCTION";
    public static final String FEATURE_STORE_AND_FORWARD = "FEATURE_STORE_AND_FORWARD";
    // Stage-4 feature-gate codes (spec 2026-12-02-fwe-edge-interfaces)
    public static final String FEATURE_OBD_PIDS              = "FEATURE_OBD_PIDS";
    public static final String FEATURE_SOMEIP_COLLECTION     = "FEATURE_SOMEIP_COLLECTION";
    public static final String FEATURE_UDS_DTC_FETCH         = "FEATURE_UDS_DTC_FETCH";
    public static final String FEATURE_CONDITION_BASED_FETCH = "FEATURE_CONDITION_BASED_FETCH";
    public static final String FEATURE_INCLUDE_ACTIVE_DTCS   = "FEATURE_INCLUDE_ACTIVE_DTCS";
    /** The row's startTime/expiryTime can't be sent (spec 2026-12-23-campaign-schedule D3). */
    public static final String SCHEDULE_INVALID          = "SCHEDULE_INVALID";

    /**
     * Largest accepted startTime/expiryTime, epoch seconds: FleetWise's expiry default 9999-12-31T00:00:00Z.
     * Equals {@code campaign_schedule.MAX_TIME} in the data-processing API.
     */
    public static final long SCHEDULE_MAX_SECONDS = 253_402_214_400L;

    /**
     * The row's schedule in milliseconds since the epoch, {@code {start, expiry}} (spec 2026-12-23-campaign-schedule
     * D3). An absent (or NULL) {@code startTime} is 0 and an absent {@code expiryTime} is {@link Long#MAX_VALUE},
     * the values every campaign was sent with before schedules, so an unscheduled row's scheme bytes and sync ID
     * don't change. A present value must be a whole number of seconds in {@code [0, SCHEDULE_MAX_SECONDS]}, and
     * the expiry must be after the start.
     *
     * @throws IllegalArgumentException with the reason when a present value can't be sent
     */
    public static long[] scheduleMs(Map<String, AttributeValue> row) {
        Long start = scheduleSeconds(row, "startTime");
        Long expiry = scheduleSeconds(row, "expiryTime");
        long startMs = start == null ? 0L : start * 1000L;
        long expiryMs = expiry == null ? Long.MAX_VALUE : expiry * 1000L;
        if (expiryMs <= startMs) {
            throw new IllegalArgumentException("expiryTime must be after startTime");
        }
        return new long[] {startMs, expiryMs};
    }

    private static Long scheduleSeconds(Map<String, AttributeValue> row, String key) {
        AttributeValue av = row.get(key);
        if (av == null || Boolean.TRUE.equals(av.nul())) return null;
        if (av.n() == null) {
            throw new IllegalArgumentException(key + " must be a number of seconds since the epoch");
        }
        BigDecimal bd;
        try {
            bd = new BigDecimal(av.n());
        } catch (NumberFormatException e) {
            throw new IllegalArgumentException(key + " must be a number of seconds since the epoch");
        }
        if (bd.signum() < 0 || bd.compareTo(BigDecimal.valueOf(SCHEDULE_MAX_SECONDS)) > 0) {
            throw new IllegalArgumentException(key + " must be between 0 and " + SCHEDULE_MAX_SECONDS);
        }
        try {
            return bd.longValueExact();
        } catch (ArithmeticException e) {
            throw new IllegalArgumentException(key + " must be a whole number of seconds");
        }
    }

    /**
     * OBD signal-ID ranges, inclusive (spec 2026-12-07-vss-6-1-signal-alignment D9; the default
     * block deployment/config/obd/obd_default_block.json). 1000–1255 is 1000 + PID; 2000–6095
     * holds the block's other OBD signals. Every ID in either range needs feature obd_pids.
     */
    static final int[][] OBD_ID_RANGES = {{1000, 1255}, {2000, 6095}};

    /** True when {@code signalId} falls in an OBD range ({@link #OBD_ID_RANGES}). */
    static boolean isObdSignal(int signalId) {
        for (int[] r : OBD_ID_RANGES) {
            if (signalId >= r[0] && signalId <= r[1]) return true;
        }
        return false;
    }

    /** A content names a held signal (collected, a signalOptions/fetch ID, or in any condition). */
    public static final String SIGNAL_HELD = "SIGNAL_HELD";

    /**
     * Signals no campaign may collect or name in a condition yet (fail closed), with the reason.
     * 4464 is Vehicle.CMS.OBD.HybridEvCurrent (OBD PID 0x9A): the sign of its
     * current bytes is not settled (VSS spec decisions "2026-12-15 13:29Z"; prompt 311). Remove the
     * entry once it is. Must equal campaign_validation.HELD_SIGNALS (services/data_processing/lambda).
     */
    public static final Map<Integer, String> HELD_SIGNALS = Collections.unmodifiableMap(
            new TreeMap<>(Collections.singletonMap(4464,
                    "OBD PID 0x9A traction battery current; its sign convention is not settled")));
    // Stage-4 fetch error codes
    public static final String FETCH_FUNCTION_UNSUPPORTED    = "FETCH_FUNCTION_UNSUPPORTED";
    public static final String FETCH_PARAMS_INVALID          = "FETCH_PARAMS_INVALID";
    public static final String FETCH_SIGNAL_NOT_COLLECTED    = "FETCH_SIGNAL_NOT_COLLECTED";
    public static final String FETCH_SIGNAL_NOT_DTC_INFO     = "FETCH_SIGNAL_NOT_DTC_INFO";
    public static final String FETCH_SIGNAL_DUPLICATE        = "FETCH_SIGNAL_DUPLICATE";
    public static final String FETCH_TRIGGER_EXCLUSIVE       = "FETCH_TRIGGER_EXCLUSIVE";
    public static final String FETCH_TRIGGER_MODE            = "FETCH_TRIGGER_MODE";
    public static final String FETCH_CONDITION_TOO_LONG      = "FETCH_CONDITION_TOO_LONG";
    public static final String FETCH_CONDITION_FUNCTION      = "FETCH_CONDITION_FUNCTION";
    // Stage-4 warning codes
    public static final String FETCH_ALWAYS_INTERVAL         = "FETCH_ALWAYS_INTERVAL";
    public static final String PARTITION_COUNT           = "PARTITION_COUNT";
    public static final String PARTITION_ID_INVALID      = "PARTITION_ID_INVALID";
    public static final String PARTITION_ID_DUPLICATE    = "PARTITION_ID_DUPLICATE";
    public static final String PARTITION_STORAGE_MISSING = "PARTITION_STORAGE_MISSING";
    public static final String PARTITION_LOCATION_DUPLICATE = "PARTITION_LOCATION_DUPLICATE";
    public static final String PARTITION_SIZE            = "PARTITION_SIZE";
    public static final String PARTITION_TTL             = "PARTITION_TTL";
    public static final String PARTITION_UPLOAD_MISSING  = "PARTITION_UPLOAD_MISSING";
    public static final String PARTITION_NAME_INVALID    = "PARTITION_NAME_INVALID";
    public static final String PARTITION_SIGNAL_UNKNOWN_ID = "PARTITION_SIGNAL_UNKNOWN_ID";
    public static final String WINDOW_PERIOD_CONFLICT    = "WINDOW_PERIOD_CONFLICT";

    // ── T8.3: per-signal sample-buffer cap ───────────────────────────────────
    public static final String SAMPLE_BUFFER_OVER_CAP    = "SAMPLE_BUFFER_OVER_CAP";

    // ── Option-key sets ──────────────────────────────────────────────────────
    //
    // These three sets are mutually exclusive and must stay in sync with the
    // vector file's fweOptionKeys / renamedOptionKeys / placementOptionKeys arrays.
    //
    // FWE_OPTIONS: truly unsupported at both content and collectionScheme level
    //              → FWE_OPTION_UNSUPPORTED
    // RENAMED_OPTIONS: FWE proto names inside collectionScheme → OPTION_RENAMED
    // PLACEMENT_OPTIONS: FleetWise D4 names at content top level → OPTION_PLACEMENT

    /** Must equal the vector file's {@code fweOptionKeys} list. */
    public static final Set<String> FWE_OPTIONS = Collections.unmodifiableSet(new HashSet<>(Arrays.asList(
            "conditionLanguageVersion",
            "dataDestinationConfigs",
            "dataExtraDimensions",
            "fixedWindowPeriodMs",
            "s3UploadMetadata"
    )));

    /** FWE proto field names used inside {@code collectionScheme} → {@code OPTION_RENAMED}. */
    public static final Set<String> RENAMED_OPTIONS = Collections.unmodifiableSet(new HashSet<>(Arrays.asList(
            "afterDurationMs",
            "compressCollectedData",
            "includeActiveDtcs",
            "minimumSamplePeriodMs",
            "persistAllCollectedData",
            "sampleBufferSize",
            "storeAndForwardConfiguration"
    )));

    /** FleetWise D4 names that belong inside {@code collectionScheme}, not at top level. */
    public static final Set<String> PLACEMENT_OPTIONS = Collections.unmodifiableSet(new HashSet<>(Arrays.asList(
            "compression",
            "dataPartitions",
            "diagnosticsMode",
            "maxSampleCount",
            "minimumSamplingIntervalMs",
            "postTriggerCollectionDuration",
            "priority",
            "signalOptions",
            "spoolingMode"
    )));

    // No ALLOWED_CONTENT_KEYS: the row is a raw DDB item and may contain many metadata
    // keys (campaignId, vehicleId, etc.) that the validator silently ignores.
    // Only specifically known-bad keys are rejected at the content level.

    // ── Valid fetch entry keys ────────────────────────────────────────────────

    private static final Set<String> FETCH_ENTRY_KEYS = Collections.unmodifiableSet(
            new HashSet<>(Arrays.asList(
                    "signalId", "functionName", "params",
                    "executionFrequencyMs", "maxExecutionCount", "conditionBased")));

    // ── Valid scheme keys per type (stage 1 — used by 2-arg delegation path) ─

    /** Stage-1 valid keys for TIME_BASED (no D4 options). */
    private static final Set<String> TIME_BASED_VALID_KEYS = Collections.unmodifiableSet(
            new HashSet<>(Arrays.asList("type", "periodMs")));

    /** Stage-1 valid keys for CONDITION_BASED (no D4 options). */
    private static final Set<String> CONDITION_BASED_VALID_KEYS = Collections.unmodifiableSet(
            new HashSet<>(Arrays.asList("type", "conditionExpression", "minimumIntervalMs", "triggerMode")));

    // ── Valid scheme keys per type (stage 2a — used by 4-arg validate) ───────

    /** Stage-2a valid keys for TIME_BASED (includes D4 options).
     * postTriggerCollectionDuration is listed so it doesn't fall to SCHEME_FIELD_UNKNOWN;
     * a separate check emits OPTION_NOT_FOR_TIME_BASED. */
    private static final Set<String> TIME_BASED_VALID_KEYS_2A = Collections.unmodifiableSet(
            new HashSet<>(Arrays.asList(
                    "type", "periodMs",
                    "spoolingMode", "compression", "priority", "diagnosticsMode",
                    "dataPartitions", "signalOptions",
                    "postTriggerCollectionDuration")));

    /** Stage-2a valid keys for CONDITION_BASED (includes D4 options). */
    private static final Set<String> CONDITION_BASED_VALID_KEYS_2A = Collections.unmodifiableSet(
            new HashSet<>(Arrays.asList(
                    "type", "conditionExpression", "triggerMode", "minimumIntervalMs",
                    "postTriggerCollectionDuration",
                    "spoolingMode", "compression", "priority", "diagnosticsMode",
                    "dataPartitions", "signalOptions")));

    // ── Partition / option constants ──────────────────────────────────────────

    private static final Pattern PARTITION_ID_RE    = Pattern.compile("^[A-Za-z0-9_-]{1,64}$");
    private static final Pattern CAMPAIGN_NAME_RE   = Pattern.compile("^[A-Za-z0-9][A-Za-z0-9_.:-]*$");

    private static final Map<String, Long> SIZE_UNIT_BYTES;
    static {
        Map<String, Long> m = new LinkedHashMap<>();
        m.put("MB", 1_048_576L);
        m.put("GB", 1_073_741_824L);
        SIZE_UNIT_BYTES = Collections.unmodifiableMap(m);
    }

    private static final Map<String, Long> TTL_UNIT_SECONDS;
    static {
        Map<String, Long> m = new LinkedHashMap<>();
        m.put("HOURS",  3_600L);
        m.put("DAYS",  86_400L);
        m.put("WEEKS", 604_800L);
        TTL_UNIT_SECONDS = Collections.unmodifiableMap(m);
    }

    private static final long UINT32_MAX = (1L << 32); // exclusive bound for bytes and seconds

    // ── ParsedCondition ──────────────────────────────────────────────────────

    /** Parsed simple comparison from a CONDITION_BASED conditionExpression. */
    public static final class ParsedCondition {
        public final int    signalId;
        public final String op;
        public final double value;

        ParsedCondition(int signalId, String op, double value) {
            this.signalId = signalId;
            this.op       = op;
            this.value    = value;
        }
    }

    // ── Inner data types for T5.1 ─────────────────────────────────────────────

    /** Per-signal options parsed from {@code collectionScheme.signalOptions}. */
    public static final class SignalOption {
        /** {@code maxSampleCount} from signalOptions (default 1). */
        public final int maxSampleCount;
        /** {@code minimumSamplingIntervalMs} from signalOptions (default 0). */
        public final long minimumSamplingIntervalMs;
        /** Zero-based index of the signal's partition (resolved from dataPartitionId). */
        public final int dataPartitionIndex;

        SignalOption(int maxSampleCount, long minimumSamplingIntervalMs, int dataPartitionIndex) {
            this.maxSampleCount             = maxSampleCount;
            this.minimumSamplingIntervalMs  = minimumSamplingIntervalMs;
            this.dataPartitionIndex         = dataPartitionIndex;
        }
    }

    /** Scheme-level options for the builder (D4). */
    public static final class SchemeOptions {
        /** {@code postTriggerCollectionDuration} in ms (0 if absent or TIME_BASED). */
        public final long postTriggerCollectionDurationMs;
        /** True when {@code spoolingMode == "TO_DISK"} (persist_all_collected_data). */
        public final boolean persistAllCollectedData;
        /** True when {@code compression == "SNAPPY"} (compress_collected_data). */
        public final boolean compressCollectedData;
        /** Priority (0 if absent). */
        public final int priority;

        SchemeOptions(long postTriggerCollectionDurationMs,
                      boolean persistAllCollectedData,
                      boolean compressCollectedData,
                      int priority) {
            this.postTriggerCollectionDurationMs = postTriggerCollectionDurationMs;
            this.persistAllCollectedData         = persistAllCollectedData;
            this.compressCollectedData           = compressCollectedData;
            this.priority                        = priority;
        }

        static final SchemeOptions EMPTY = new SchemeOptions(0, false, false, 0);
    }

    /** A validated store-and-forward partition (D11). */
    public static final class ValidatedPartition {
        /** Partition id string (from the row). */
        public final String id;
        /** Storage location string (last path component, F22). */
        public final String storageLocation;
        /** maximumSize in bytes (0 if not specified). */
        public final long maximumSizeBytes;
        /** minimumTimeToLive in seconds (0 if not specified). */
        public final long minimumTimeLiveSeconds;
        /** Parsed upload-condition AST. Non-null when uploadOptions.expression parsed OK. */
        public final ConditionAst uploadConditionAst;

        ValidatedPartition(String id, String storageLocation,
                           long maximumSizeBytes, long minimumTimeLiveSeconds,
                           ConditionAst uploadConditionAst) {
            this.id                   = id;
            this.storageLocation      = storageLocation;
            this.maximumSizeBytes     = maximumSizeBytes;
            this.minimumTimeLiveSeconds = minimumTimeLiveSeconds;
            this.uploadConditionAst   = uploadConditionAst;
        }
    }

    // ── ValidationResult ─────────────────────────────────────────────────────

    /** Result of a single validate() call. */
    public static final class ValidationResult {
        public final List<String>  errorCodes;
        public final List<String>  errorMessages;
        /** Non-null only when validation succeeds and the scheme is CONDITION_BASED. */
        public final ParsedCondition condition;
        /**
         * Non-null when the scheme is CONDITION_BASED and the expression parsed
         * successfully. Null when there was a parse error or the scheme is TIME_BASED.
         */
        public final ConditionAst conditionAst;
        /**
         * Signal IDs present in signalsToCollect that the named manifest cannot decode.
         * Non-empty even when errorCodes is empty (a warning, not a refusal).
         */
        public final List<Integer> undecodableSignals;
        /**
         * Signal IDs that appeared more than once in signalsToCollect, sorted ascending.
         * Non-empty signals a warning; the row is NOT refused.
         */
        public final List<Integer> duplicateSignals;
        /**
         * Deduplicated signalsToCollect entries, first occurrence wins.
         * This is the list that should be used for further processing.
         */
        public final List<Integer> normalizedSignals;

        // ── T5.1 builder fields (populated by the 4-arg validate) ────────────

        /**
         * Per-signal options keyed by signal ID.
         * Empty map when no {@code signalOptions} are present.
         */
        public final Map<Integer, SignalOption> signalOptionsMap;

        /**
         * Validated store-and-forward partitions in list order.
         * Empty when {@code dataPartitions} is absent or S&F is feature-gated off.
         */
        public final List<ValidatedPartition> partitions;

        /**
         * Scheme-level options for the builder (D4).
         * Never null; defaults to all-zero/false when absent.
         */
        public final SchemeOptions schemeOptions;

        /**
         * Warning codes (non-fatal conditions, e.g. FETCH_ALWAYS_INTERVAL).
         * Never null; empty when no warnings.
         */
        public final List<String> warningCodes;

        /**
         * True when {@code diagnosticsMode == "SEND_ACTIVE_DTCS"} and the
         * {@code include_active_dtcs} feature is enabled.  The builder sets
         * {@code includeActiveDtcs} on the CollectionScheme proto when true.
         */
        public final boolean includeActiveDtcs;

        ValidationResult(List<String> errorCodes, List<String> errorMessages,
                         ParsedCondition condition, ConditionAst conditionAst,
                         List<Integer> undecodableSignals,
                         List<Integer> duplicateSignals, List<Integer> normalizedSignals,
                         Map<Integer, SignalOption> signalOptionsMap,
                         List<ValidatedPartition> partitions,
                         SchemeOptions schemeOptions,
                         List<String> warningCodes,
                         boolean includeActiveDtcs) {
            this.errorCodes         = Collections.unmodifiableList(errorCodes);
            this.errorMessages      = Collections.unmodifiableList(errorMessages);
            this.condition          = condition;
            this.conditionAst       = conditionAst;
            this.undecodableSignals = Collections.unmodifiableList(undecodableSignals);
            this.duplicateSignals   = Collections.unmodifiableList(duplicateSignals);
            this.normalizedSignals  = Collections.unmodifiableList(normalizedSignals);
            this.signalOptionsMap   = Collections.unmodifiableMap(signalOptionsMap);
            this.partitions         = Collections.unmodifiableList(partitions);
            this.schemeOptions      = schemeOptions;
            this.warningCodes       = Collections.unmodifiableList(warningCodes);
            this.includeActiveDtcs  = includeActiveDtcs;
        }

        /**
         * Retired signal IDs in signalsToCollect and the canonical each was converted to
         * (spec D10, prompt 263), ascending by retired ID. Empty when none; never null.
         * {@link #normalizedSignals} already carries the canonicals.
         */
        private Map<Integer, Integer> convertedSignals = Collections.emptyMap();

        /** See {@link #convertedSignals}. */
        public Map<Integer, Integer> convertedSignals() {
            return convertedSignals;
        }

        private ValidationResult withConvertedSignals(Map<Integer, Integer> c) {
            this.convertedSignals = Collections.unmodifiableMap(new TreeMap<>(c));
            return this;
        }

        public boolean isOk() {
            return errorCodes.isEmpty();
        }
    }

    private CampaignSchemeValidator() {}

    // ── Name validation ───────────────────────────────────────────────────────

    /**
     * Validates a campaign name for use as the base part of a sync ID.
     */
    public static String validateName(String name) {
        if (name != null && name.contains("@")) {
            return NAME_HAS_AT;
        }
        if (name != null && name.length() > MAX_NAME_LENGTH) {
            return NAME_TOO_LONG;
        }
        return null;
    }

    // ── 2-argument entry point (backward compat) ─────────────────────────────

    /**
     * Validates the campaign content fields of a DynamoDB row.
     * Delegates to {@link #validate(Map, Set, Set, Set, AgentFeatures)} with no string
     * signal IDs, no catalog IDs, and the CMS deployed baseline features
     * ({@link AgentFeatures#CMS_BASELINE}: all off except {@code udsDtcFetch=true}).
     *
     * @param row               DynamoDB item
     * @param manifestSignalIds Set of signal IDs the current decoder manifest can decode
     */
    public static ValidationResult validate(Map<String, AttributeValue> row,
                                            Set<Integer> manifestSignalIds) {
        return validate(row, manifestSignalIds, Collections.emptySet(),
                        Collections.emptySet(), AgentFeatures.CMS_BASELINE);
    }

    // ── 4-argument entry point (stage 2a backward compat) ────────────────────

    /**
     * Validates without catalog awareness. Delegates to the 5-argument overload
     * with an empty catalog set.
     */
    public static ValidationResult validate(Map<String, AttributeValue> row,
                                            Set<Integer> manifestSignalIds,
                                            Set<Integer> stringSignalIds,
                                            AgentFeatures features) {
        return validate(row, manifestSignalIds, stringSignalIds,
                        Collections.emptySet(), features);
    }

    // ── 5-argument entry point (stage 2a with catalog) ────────────────────────

    /**
     * Validates the campaign content fields of a DynamoDB row (spec D2, D4, D11, D12).
     *
     * @param row               DynamoDB item (may also contain metadata keys that are ignored)
     * @param manifestSignalIds Set of signal IDs the current decoder manifest can decode
     * @param stringSignalIds   Set of signal IDs whose primitive type is STRING
     * @param catalogSignalIds  Set of all known signal IDs (catalog); when non-empty a
     *                          signal absent from both catalog and manifest is refused with
     *                          CONDITION_SIGNAL_UNKNOWN instead of CONDITION_SIGNAL_UNDECODABLE
     * @param features          Agent feature-gate settings; must not be null
     */
    public static ValidationResult validate(Map<String, AttributeValue> row,
                                            Set<Integer> manifestSignalIds,
                                            Set<Integer> stringSignalIds,
                                            Set<Integer> catalogSignalIds,
                                            AgentFeatures features) {
        List<String> codes    = new ArrayList<>();
        List<String> messages = new ArrayList<>();

        // ── 1. Content-level key check ────────────────────────────────────────
        // The row is a raw DDB item and may contain many metadata keys (campaignId,
        // vehicleId, etc.) that are silently ignored.  Only known-bad option keys
        // are reported:
        //   • PLACEMENT_OPTIONS placed at top level instead of inside collectionScheme
        //   • FWE_OPTIONS / RENAMED_OPTIONS that are not supported at content level
        for (Map.Entry<String, AttributeValue> e : row.entrySet()) {
            String key = e.getKey();
            if (PLACEMENT_OPTIONS.contains(key)) {
                addError(codes, messages, OPTION_PLACEMENT,
                         key + ": this option belongs inside collectionScheme, not at the top level");
            } else if (FWE_OPTIONS.contains(key) || RENAMED_OPTIONS.contains(key)) {
                addError(codes, messages, FWE_OPTION_UNSUPPORTED,
                         "field '" + key + "' is not supported");
            }
            // All other keys (metadata like campaignId, vehicleId, etc.) are ignored.
        }
        // Spec 2026-12-23-campaign-schedule D3: a schedule the builder can't send refuses the row.
        try {
            scheduleMs(row);
        } catch (IllegalArgumentException e) {
            addError(codes, messages, SCHEDULE_INVALID, e.getMessage());
        }
        // Do NOT early-return on content-level errors; continue to validate the scheme.

        // ── 2. collectionScheme map ───────────────────────────────────────────
        AttributeValue csAv = row.get("collectionScheme");
        Map<String, AttributeValue> cs =
                (csAv != null && csAv.hasM()) ? csAv.m() : Collections.emptyMap();

        // ── 3. Determine scheme type ──────────────────────────────────────────
        AttributeValue typeAv = cs.get("type");
        String type;
        if (typeAv == null || Boolean.TRUE.equals(typeAv.nul())) {
            addError(codes, messages, TYPE_MISSING, "collectionScheme.type is required");
            return earlyResult(codes, messages, null);
        } else if (typeAv.s() == null) {
            addError(codes, messages, TYPE_UNKNOWN, "collectionScheme.type must be a string");
            return earlyResult(codes, messages, null);
        } else if (typeAv.s().isEmpty()) {
            addError(codes, messages, TYPE_MISSING, "collectionScheme.type is required");
            return earlyResult(codes, messages, null);
        } else {
            type = typeAv.s();
        }

        // ── 4. Determine valid key set (2a expanded) ──────────────────────────
        Set<String> validSchemeKeys;
        if ("TIME_BASED".equals(type)) {
            validSchemeKeys = TIME_BASED_VALID_KEYS_2A;
        } else if ("CONDITION_BASED".equals(type)) {
            validSchemeKeys = CONDITION_BASED_VALID_KEYS_2A;
        } else {
            addError(codes, messages, TYPE_UNKNOWN,
                     "unsupported collectionScheme.type: '" + type + "'");
            return earlyResult(codes, messages, null);
        }

        // ── 5. Scheme key check: renamed → OPTION_RENAMED, FWE-only → FWE_OPTION_UNSUPPORTED ──
        for (String key : cs.keySet()) {
            if (validSchemeKeys.contains(key)) continue;
            if (RENAMED_OPTIONS.contains(key)) {
                addError(codes, messages, OPTION_RENAMED,
                         "collectionScheme." + key + ": use the FleetWise field name instead (see docs)");
            } else if (FWE_OPTIONS.contains(key)) {
                addError(codes, messages, FWE_OPTION_UNSUPPORTED,
                         "collectionScheme field '" + key + "' is not supported");
            } else {
                addError(codes, messages, SCHEME_FIELD_UNKNOWN,
                         "unknown collectionScheme field: '" + key + "'");
            }
        }
        if (!codes.isEmpty()) return earlyResult(codes, messages, null);

        // ── 6. Type-specific validation ───────────────────────────────────────
        ParsedCondition          condition       = null;
        ConditionAst             conditionAst    = null;
        // Window periods from the collection condition for cross-expression conflict check.
        Map<Integer, Set<Integer>> collWindowPeriods = Collections.emptyMap();

        // W2: stage-4 gates always apply with the features passed in; no sentinel on stringSignalIds.

        if ("TIME_BASED".equals(type)) {
            AttributeValue pav = cs.get("periodMs");
            if (pav == null || Boolean.TRUE.equals(pav.nul())) {
                addError(codes, messages, PERIOD_MISSING,
                         "collectionScheme.periodMs is required for TIME_BASED");
            } else if (pav.n() == null || !isIntegerN(pav)) {
                addError(codes, messages, PERIOD_NOT_INTEGER,
                         "collectionScheme.periodMs must be an integer");
            } else {
                long p = toLongSaturating(pav.n());
                if (p < 1_000L || p > 86_400_000L) {
                    addError(codes, messages, PERIOD_RANGE,
                             "collectionScheme.periodMs must be 1000–86400000 ms (CMS limit)");
                }
            }

            // postTriggerCollectionDuration is not for TIME_BASED
            if (cs.containsKey("postTriggerCollectionDuration")) {
                addError(codes, messages, OPTION_NOT_FOR_TIME_BASED,
                         "collectionScheme.postTriggerCollectionDuration is only valid for CONDITION_BASED campaigns");
            }

        } else { // CONDITION_BASED
            String expr = getStr(cs, "conditionExpression");
            if (expr == null || expr.trim().isEmpty()) {
                addError(codes, messages, CONDITION_MISSING,
                         "collectionScheme.conditionExpression is required for CONDITION_BASED");
            } else {
                ConditionAst ast = ConditionParser.parse(expr, manifestSignalIds,
                                                          stringSignalIds);
                if (ast.isError()) {
                    String base = ast.errorMessage() != null
                            ? ast.errorMessage()
                            : "conditionExpression: " + ast.errorCode();
                    String msg = base + ": '" + expr.trim() + "'";
                    addError(codes, messages, ast.errorCode(), msg);
                } else {
                    conditionAst       = ast;
                    condition          = simpleConditionFrom(ast);
                    collWindowPeriods  = ast.windowPeriods();

                    // Feature gate: custom functions
                    if (!features.customFunctionExamples && treeHasCustomFunctions(ast)) {
                        addError(codes, messages, FEATURE_CUSTOM_FUNCTION,
                                 "conditionExpression: custom functions (math and multi_rising_edge_trigger) "
                                 + "are not enabled in this deployment's FWE agent "
                                 + "(feature custom_function_examples)");
                    }
                    // Feature gate: python custom functions (spec p481 D4)
                    if (!features.pythonCustomFunctions && treeHasPythonFunction(ast)) {
                        addError(codes, messages, FEATURE_PYTHON_FUNCTION,
                                 "conditionExpression: custom_function('python', ...) is not enabled in this "
                                 + "deployment's FWE agent (feature python_custom_functions)");
                    }

                    // Stage-4: OBD/SOME/IP signal range checks in condition signals.
                    // W2: gates always apply — no sentinel on stringSignalIds.
                    // MUTANT-CHECK-W2-OBD: restoring an isEmpty() sentinel disables this check
                    //   when the STRING set is empty even with features off →
                    //   testSomeipConditionSignalRefusedWithAllOff_emptyStringSet fails ✓
                    for (int sigId : ast.signalIds()) {
                        if (isObdSignal(sigId) && !features.obdPids) {
                            addError(codes, messages, FEATURE_OBD_PIDS,
                                     "conditionExpression signal " + sigId
                                     + " is an OBD signal (ranges 1000–1255, 2000–6095); feature obd_pids is not enabled");
                            break;
                        }
                        if (sigId >= 1300 && sigId <= 1346 && !features.someipCollection) {
                            addError(codes, messages, FEATURE_SOMEIP_COLLECTION,
                                     "conditionExpression signal " + sigId
                                     + " is a SOME/IP signal (range 1300–1346); feature someip_collection is not enabled");
                            break;
                        }
                    }
                }
            }

            // triggerMode
            AttributeValue tmAv = cs.get("triggerMode");
            if (tmAv != null) {
                String tm = tmAv.s();
                if (tm == null) {
                    addError(codes, messages, TRIGGER_MODE,
                             "triggerMode must be a string (RISING_EDGE or ALWAYS)");
                } else if (!"RISING_EDGE".equals(tm) && !"ALWAYS".equals(tm)) {
                    addError(codes, messages, TRIGGER_MODE,
                             "triggerMode must be RISING_EDGE or ALWAYS, got: '" + tm + "'");
                }
            }

            // minimumIntervalMs
            AttributeValue miav = cs.get("minimumIntervalMs");
            if (miav != null) {
                if (miav.n() == null || !isIntegerN(miav)) {
                    addError(codes, messages, MIN_INTERVAL_NOT_INTEGER,
                             "minimumIntervalMs must be an integer");
                } else {
                    long mi = toLongSaturating(miav.n());
                    if (mi < 0L || mi > 4_294_967_295L) {
                        addError(codes, messages, MIN_INTERVAL_RANGE,
                                 "minimumIntervalMs must be 0–4294967295");
                    }
                }
            }

            // postTriggerCollectionDuration: integer 0..600,000
            AttributeValue ptcdAv = cs.get("postTriggerCollectionDuration");
            if (ptcdAv != null) {
                if (ptcdAv.n() == null || !isIntegerN(ptcdAv)) {
                    addError(codes, messages, OPTION_VALUE,
                             "collectionScheme.postTriggerCollectionDuration must be an integer");
                } else {
                    long ptcd = toLongSaturating(ptcdAv.n());
                    if (ptcd < 0L || ptcd > 600_000L) {
                        addError(codes, messages, OPTION_VALUE,
                                 "collectionScheme.postTriggerCollectionDuration " + ptcd
                                 + " out of range [0, 600000]");
                    }
                }
            }
        }

        if (!codes.isEmpty()) return earlyResult(codes, messages, condition);

        // ── 7. D4 common options (both types) ─────────────────────────────────

        // spoolingMode
        {
            AttributeValue spoolingAv = cs.get("spoolingMode");
            if (spoolingAv != null && !Boolean.TRUE.equals(spoolingAv.nul())) {
                if (spoolingAv.bool() != null) {
                    addError(codes, messages, OPTION_VALUE,
                             "collectionScheme.spoolingMode must be a string (OFF or TO_DISK), not BOOL");
                } else if (spoolingAv.s() == null) {
                    addError(codes, messages, OPTION_VALUE,
                             "collectionScheme.spoolingMode must be a string (OFF or TO_DISK)");
                } else {
                    String spooling = spoolingAv.s();
                    if (!"OFF".equals(spooling) && !"TO_DISK".equals(spooling)) {
                        addError(codes, messages, OPTION_VALUE,
                                 "collectionScheme.spoolingMode " + sanitize(spooling)
                                 + " must be OFF or TO_DISK");
                    }
                }
            }
        }

        // compression
        {
            AttributeValue compressionAv = cs.get("compression");
            if (compressionAv != null && !Boolean.TRUE.equals(compressionAv.nul())) {
                if (compressionAv.bool() != null) {
                    addError(codes, messages, OPTION_VALUE,
                             "collectionScheme.compression must be a string (OFF or SNAPPY), not BOOL");
                } else if (compressionAv.s() == null) {
                    addError(codes, messages, OPTION_VALUE,
                             "collectionScheme.compression must be a string (OFF or SNAPPY)");
                } else {
                    String compression = compressionAv.s();
                    if (!"OFF".equals(compression) && !"SNAPPY".equals(compression)) {
                        addError(codes, messages, OPTION_VALUE,
                                 "collectionScheme.compression " + sanitize(compression)
                                 + " must be OFF or SNAPPY");
                    }
                }
            }
        }

        // priority
        AttributeValue prioAv = cs.get("priority");
        if (prioAv != null) {
            if (prioAv.n() == null || !isIntegerN(prioAv)) {
                addError(codes, messages, OPTION_VALUE,
                         "collectionScheme.priority must be an integer");
            } else {
                long prio = toLongSaturating(prioAv.n());
                if (prio < 0L || prio > 2_147_483_647L) {
                    addError(codes, messages, OPTION_VALUE,
                             "collectionScheme.priority " + prio + " out of range [0, 2147483647]");
                }
            }
        }

        // diagnosticsMode: OFF or SEND_ACTIVE_DTCS (feature-gated); BOOL and non-string refused
        boolean sendActiveDtcs = false;
        {
            AttributeValue diagAv = cs.get("diagnosticsMode");
            if (diagAv != null && !Boolean.TRUE.equals(diagAv.nul())) {
                if (diagAv.bool() != null) {
                    addError(codes, messages, OPTION_VALUE,
                             "collectionScheme.diagnosticsMode must be a string (OFF or SEND_ACTIVE_DTCS), not BOOL");
                } else if (diagAv.s() == null) {
                    addError(codes, messages, OPTION_VALUE,
                             "collectionScheme.diagnosticsMode must be a string (OFF or SEND_ACTIVE_DTCS)");
                } else {
                    String diag = diagAv.s();
                    if ("SEND_ACTIVE_DTCS".equals(diag)) {
                        // W2: SEND_ACTIVE_DTCS is never accepted-and-dropped; always refuse when
                        // feature is off regardless of stringSignalIds. Sentinel removed.
                        // MUTANT-CHECK-W2-DTCS: gating on !stringSignalIds.isEmpty() lets
                        //   SEND_ACTIVE_DTCS through silently when string set is empty → test fails ✓
                        if (!features.includeActiveDtcs) {
                            addError(codes, messages, FEATURE_INCLUDE_ACTIVE_DTCS,
                                     "collectionScheme.diagnosticsMode SEND_ACTIVE_DTCS: "
                                     + "feature include_active_dtcs is not enabled in this deployment");
                        } else {
                            sendActiveDtcs = true;
                        }
                    } else if (!"OFF".equals(diag)) {
                        addError(codes, messages, OPTION_VALUE,
                                 "collectionScheme.diagnosticsMode " + sanitize(diag)
                                 + ": must be OFF or SEND_ACTIVE_DTCS");
                    }
                }
            }
        }

        // ── 8. D11 partitions / feature gate ──────────────────────────────────
        List<ValidatedPartition> validatedPartitions = Collections.emptyList();
        Map<String, Integer>     partitionIndexById  = Collections.emptyMap(); // id → 0-based index

        if (cs.containsKey("dataPartitions")) {
            if (!features.storeAndForward) {
                addError(codes, messages, FEATURE_STORE_AND_FORWARD,
                         "collectionScheme.dataPartitions: this deployment's FWE agent "
                         + "isn't built with store and forward (feature store_and_forward)");
            } else {
                // campaignName from row
                String campaignName = null;
                AttributeValue cnAv = row.get("campaignName");
                if (cnAv != null && cnAv.s() != null) campaignName = cnAv.s();

                List<ValidatedPartition>  pList  = new ArrayList<>();
                Map<String, Integer>      pIdx   = new LinkedHashMap<>();
                Set<String>               pIds   = validatePartitions(
                        cs, manifestSignalIds, stringSignalIds, catalogSignalIds,
                        features, collWindowPeriods,
                        campaignName, pList, pIdx, codes, messages);
                validatedPartitions = pList;
                partitionIndexById  = pIdx;
            }
        }

        // ── 9. signalsToCollect ───────────────────────────────────────────────
        AttributeValue stcAv = row.get("signalsToCollect");
        if (stcAv != null && !stcAv.hasL() && !Boolean.TRUE.equals(stcAv.nul())) {
            addError(codes, messages, SIGNAL_NOT_INTEGER, "signalsToCollect must be a list of integers");
            return earlyResult(codes, messages, condition);
        }
        List<AttributeValue> sigs = (stcAv != null && stcAv.hasL()) ? stcAv.l() : null;

        if (sigs == null || sigs.isEmpty()) {
            addError(codes, messages, SIGNALS_EMPTY,
                     "signalsToCollect is required and must not be empty");
            return earlyResult(codes, messages, condition);
        }

        // seen holds canonical IDs (spec D10: a retired ID is converted to its canonical, so the
        // car collects the canonical signal instead of the row losing it as undecodable;
        // prompt 263). rawSeen detects duplicates as written: a retired ID next to its own
        // canonical is a conversion (convertedSignals), not a duplicate.
        Set<Integer>  seen         = new LinkedHashSet<>();
        Set<Integer>  rawSeen      = new HashSet<>();
        Set<Integer>  duplicateSet = new TreeSet<>();
        Map<Integer, Integer> converted = new TreeMap<>();
        // IDs a signalOptions key or a signalsToFetch signalId names are kept as written: those
        // checks match against the collected set, so converting only the collected ID would turn
        // today's undecodable warning into a refusal (review p263 c1 W1).
        Set<Integer>  pinned       = idsNamedOutsideCollect(cs, row.get("signalsToFetch"));
        boolean       sigError     = false;

        for (AttributeValue sv : sigs) {
            if (sv.n() == null) {
                addError(codes, messages, SIGNAL_NOT_INTEGER,
                         "every signalsToCollect entry must be an integer");
                sigError = true;
                break;
            }
            if (!isIntegerN(sv)) {
                addError(codes, messages, SIGNAL_NOT_INTEGER,
                         "every signalsToCollect entry must be an integer");
                sigError = true;
                break;
            }
            long id;
            try {
                id = toLongSaturating(sv.n());
            } catch (NumberFormatException e) {
                addError(codes, messages, SIGNAL_NOT_INTEGER,
                         "every signalsToCollect entry must be an integer");
                sigError = true;
                break;
            }
            if (id <= 0 || id > Integer.MAX_VALUE) {
                addError(codes, messages, SIGNAL_ID_RANGE,
                         "signalsToCollect signal ID out of range: " + id);
                sigError = true;
                break;
            }
            int raw = (int) id;
            int canon = pinned.contains(raw) ? raw : convertRetired(raw, manifestSignalIds);
            if (canon != raw) converted.put(raw, canon);
            if (!rawSeen.add(raw)) {
                duplicateSet.add(raw);
            }
            seen.add(canon);
        }

        List<Integer> undecodable      = new ArrayList<>();
        List<Integer> duplicateSignals = new ArrayList<>(duplicateSet);
        List<Integer> normalizedSignals = new ArrayList<>(seen);

        if (!sigError) {
            for (int id : seen) {
                if (!manifestSignalIds.contains(id)) {
                    undecodable.add(id);
                }
            }
        }

        // ── 9b. Signal range checks (stage-4 feature gates) ──────────────────
        // W2: gates always apply — no sentinel on stringSignalIds.
        if (!sigError) {
            for (int id : seen) {
                // OBD signals: IDs 1000–1255 and 2000–6095 require obd_pids feature
                if (isObdSignal(id) && !features.obdPids) {
                    addError(codes, messages, FEATURE_OBD_PIDS,
                             "signalsToCollect signal " + id
                             + " is an OBD signal (ranges 1000–1255, 2000–6095); feature obd_pids is not enabled");
                    break;
                }
                // SOME/IP: IDs 1300–1346 require someip_collection feature
                if (id >= 1300 && id <= 1346 && !features.someipCollection) {
                    addError(codes, messages, FEATURE_SOMEIP_COLLECTION,
                             "signalsToCollect signal " + id
                             + " is a SOME/IP signal (range 1300–1346); feature someip_collection is not enabled");
                    break;
                }
            }
        }

        // ── 10. signalOptions ─────────────────────────────────────────────────
        Map<Integer, SignalOption> signalOptionsResult = new LinkedHashMap<>();
        validateSignalOptions(cs, seen, partitionIndexById, signalOptionsResult, codes, messages, features);

        // ── 11. signalsToFetch (routing: s4 vs backward-compat) ─────────────────
        //
        // S4 mode (validateFetchEntryS4):
        //   • udsDtcFetch=true: full validation including trigger, params range, signal checks
        // Feature-gate mode (FEATURE_UDS_DTC_FETCH):
        //   • udsDtcFetch=false AND fetchList non-empty: refuse (gate always fires; no sentinel)
        //   W2: removed the !stringSignalIds.isEmpty() sentinel — the gate fires regardless of
        //   whether the STRING set is populated.
        // Backward-compat mode:
        //   • udsDtcFetch=false AND fetchList empty: no-op (empty loop)
        List<String> fetchWarnings = new ArrayList<>();
        // W4: collect window periods from fetch conditions for cross-expression conflict check
        Map<Integer, Set<Integer>> fetchWindowPeriods = new LinkedHashMap<>();
        AttributeValue stfAv = row.get("signalsToFetch");
        if (stfAv != null) {
            if (!stfAv.hasL()) {
                addError(codes, messages, FETCH_ENTRY_INVALID, "signalsToFetch must be a list");
            } else {
                List<AttributeValue> fetchList = stfAv.l();
                if (features.udsDtcFetch) {
                    // S4 path: full validation
                    Set<Integer> seenFetchSignalIds = new LinkedHashSet<>();
                    for (AttributeValue entryAv : fetchList) {
                        validateFetchEntryS4(entryAv, manifestSignalIds, stringSignalIds,
                                             catalogSignalIds, seen, seenFetchSignalIds,
                                             features, codes, messages, fetchWarnings,
                                             fetchWindowPeriods);
                    }
                } else if (!fetchList.isEmpty()) {
                    // W2: FEATURE_UDS_DTC_FETCH gate fires regardless of STRING-set population.
                    // MUTANT-CHECK-W2-FETCH: restoring && !stringSignalIds.isEmpty() lets
                    //   DTC_QUERY through with an empty STRING set → testFetchEntryRefusedWithAllOff fails ✓
                    addError(codes, messages, FEATURE_UDS_DTC_FETCH,
                             "signalsToFetch: feature uds_dtc_fetch is not enabled in this deployment");
                }
                // else: fetchList empty — no-op (backward-compat; nothing to validate)
            }
        }

        // ── 11c. W4: Cross-expression window period conflict for fetch conditions ────────────
        // Check fetch condition windows against collection and upload condition windows.
        // MUTANT-CHECK-W4-conflict: not merging fetch windows allows conflict to go undetected ✓
        if (!fetchWindowPeriods.isEmpty()) {
            Map<Integer, Set<Integer>> allWp = new LinkedHashMap<>();
            for (Map.Entry<Integer, Set<Integer>> e : collWindowPeriods.entrySet()) {
                allWp.computeIfAbsent(e.getKey(), k -> new HashSet<>()).addAll(e.getValue());
            }
            for (ValidatedPartition part : validatedPartitions) {
                if (part.uploadConditionAst != null && !part.uploadConditionAst.isError()) {
                    for (Map.Entry<Integer, Set<Integer>> e :
                            part.uploadConditionAst.windowPeriods().entrySet()) {
                        allWp.computeIfAbsent(e.getKey(), k -> new HashSet<>()).addAll(e.getValue());
                    }
                }
            }
            for (Map.Entry<Integer, Set<Integer>> e : fetchWindowPeriods.entrySet()) {
                allWp.computeIfAbsent(e.getKey(), k -> new HashSet<>()).addAll(e.getValue());
            }
            if (!codes.contains(WINDOW_PERIOD_CONFLICT)) {
                for (Map.Entry<Integer, Set<Integer>> e : allWp.entrySet()) {
                    if (e.getValue().size() > 1) {
                        addError(codes, messages, WINDOW_PERIOD_CONFLICT,
                                 "signal " + e.getKey() + " uses different window periods "
                                 + new TreeSet<>(e.getValue())
                                 + " across the collection, upload and fetch conditions");
                        break;
                    }
                }
            }
        }

        // ── 11d. Held signals (fail closed; HELD_SIGNALS) ────────────────────
        addHeldSignalErrors(row, cs, rawSeen, seen, codes, messages);

        // ── 11b. NO_DECODABLE_SIGNALS (D5 rule 3): fires only when no other error is
        //  present, so CONDITION_SIGNAL_UNDECODABLE and FETCH_SIGNAL_UNDECODABLE win when
        //  they are present. When at least one collected signal is decodable, the remaining
        //  undecodable signals stay in undecodableSignals as a warning (not a refusal).
        if (codes.isEmpty() && !sigError && !seen.isEmpty() && undecodable.size() == seen.size()) {
            addError(codes, messages, NO_DECODABLE_SIGNALS,
                     "no collected signal is decodable by this car's decoder manifest");
        }

        // ── 12. Build SchemeOptions ───────────────────────────────────────────
        SchemeOptions schemeOpts = buildSchemeOptions(cs, type);

        return new ValidationResult(codes, messages, condition, conditionAst, undecodable,
                                    duplicateSignals, normalizedSignals,
                                    signalOptionsResult, validatedPartitions, schemeOpts,
                                    fetchWarnings, sendActiveDtcs)
                .withConvertedSignals(converted);
    }

    // ── Partition validation ──────────────────────────────────────────────────

    /**
     * Validates {@code collectionScheme.dataPartitions} per spec D11.
     * Populates {@code pListOut} with validated partitions and {@code pIdxOut} with
     * partition-id → 0-based-index mappings.  Returns the set of valid partition IDs.
     */
    private static Set<String> validatePartitions(
            Map<String, AttributeValue> cs,
            Set<Integer> manifestSignalIds,
            Set<Integer> stringSignalIds,
            Set<Integer> catalogSignalIds,
            AgentFeatures features,
            Map<Integer, Set<Integer>> collWindowPeriods,
            String campaignName,
            List<ValidatedPartition> pListOut,
            Map<String, Integer> pIdxOut,
            List<String> codes, List<String> messages) {

        AttributeValue dpAv = cs.get("dataPartitions");
        if (dpAv == null || !dpAv.hasL()) {
            addError(codes, messages, PARTITION_STORAGE_MISSING,
                     "collectionScheme.dataPartitions must be a list");
            return Collections.emptySet();
        }

        List<AttributeValue> partitions = dpAv.l();
        int pCount = partitions.size();
        if (pCount == 0) {
            addError(codes, messages, PARTITION_COUNT,
                     "collectionScheme.dataPartitions must have 1 to 20 partitions; got 0");
            return Collections.emptySet();
        }
        if (pCount > 20) {
            addError(codes, messages, PARTITION_COUNT,
                     "collectionScheme.dataPartitions: at most 20 partitions allowed; got " + pCount);
            return Collections.emptySet();
        }

        long maxPartitionBytes = features.maxPartitionBytes;

        // Merged window periods from collection condition + all upload conditions
        Map<Integer, Set<Integer>> mergedWp = new LinkedHashMap<>();
        for (Map.Entry<Integer, Set<Integer>> e : collWindowPeriods.entrySet()) {
            mergedWp.computeIfAbsent(e.getKey(), k -> new HashSet<>()).addAll(e.getValue());
        }

        Set<String> seenIds   = new LinkedHashSet<>();
        Set<String> seenLocs  = new LinkedHashSet<>();
        Set<String> validIds  = new LinkedHashSet<>();

        for (int idx = 0; idx < pCount; idx++) {
            AttributeValue partAv = partitions.get(idx);
            Map<String, AttributeValue> part =
                    (partAv != null && partAv.hasM()) ? partAv.m() : Collections.emptyMap();

            // --- id ---
            String pId = getStr(part, "id");
            if (pId == null) {
                addError(codes, messages, PARTITION_ID_INVALID,
                         "dataPartitions[" + idx + "]: id is required");
                continue;
            }
            if (!PARTITION_ID_RE.matcher(pId).matches()) {
                addError(codes, messages, PARTITION_ID_INVALID,
                         "dataPartitions[" + idx + "].id: " + sanitize(pId)
                         + " does not match [A-Za-z0-9_-]{1,64}");
                continue;
            }
            if (seenIds.contains(pId)) {
                addError(codes, messages, PARTITION_ID_DUPLICATE,
                         "dataPartitions: duplicate partition id " + sanitize(pId));
            } else {
                seenIds.add(pId);
                validIds.add(pId);
                pIdxOut.put(pId, idx);
            }

            // --- storageOptions ---
            AttributeValue storageAv = part.get("storageOptions");
            String storageLocation   = null;
            long   maximumSizeBytes  = 0L;
            long   minimumTtlSecs    = 0L;

            if (storageAv == null || !storageAv.hasM()) {
                addError(codes, messages, PARTITION_STORAGE_MISSING,
                         "dataPartitions[" + idx + "] (" + sanitize(pId) + "): storageOptions is required");
                // Fall through to still check uploadOptions (for window-period collection)
            } else {
                Map<String, AttributeValue> storage = storageAv.m();

                // storageLocation
                String loc = getStr(storage, "storageLocation");
                if (loc == null || !PARTITION_ID_RE.matcher(loc).matches()) {
                    addError(codes, messages, PARTITION_LOCATION_DUPLICATE,
                             "dataPartitions[" + idx + "] (" + sanitize(pId)
                             + "): storageLocation must match [A-Za-z0-9_-]{1,64}");
                } else if (seenLocs.contains(loc)) {
                    addError(codes, messages, PARTITION_LOCATION_DUPLICATE,
                             "dataPartitions: storageLocation " + sanitize(loc)
                             + " used by more than one partition");
                } else {
                    seenLocs.add(loc);
                    storageLocation = loc;
                }

                // maximumSize — required; must be a map with valid unit and positive value
                AttributeValue maxSizeAv = storage.get("maximumSize");
                if (maxSizeAv == null || !maxSizeAv.hasM()) {
                    addError(codes, messages, PARTITION_SIZE,
                             "dataPartitions[" + idx + "] (" + sanitize(pId)
                             + "): maximumSize (map with unit and value) is required");
                } else {
                    Map<String, AttributeValue> maxSize = maxSizeAv.m();
                    String unit  = getStr(maxSize, "unit");
                    AttributeValue valAv = maxSize.get("value");
                    if (!SIZE_UNIT_BYTES.containsKey(unit)) {
                        addError(codes, messages, PARTITION_SIZE,
                                 "dataPartitions[" + idx + "] (" + sanitize(pId)
                                 + "): maximumSize.unit must be MB or GB");
                    } else if (valAv == null || valAv.n() == null || !isIntegerN(valAv)) {
                        addError(codes, messages, PARTITION_SIZE,
                                 "dataPartitions[" + idx + "] (" + sanitize(pId)
                                 + "): maximumSize.value must be a positive integer");
                    } else {
                        long sizeValue = toLongSaturating(valAv.n());
                        if (sizeValue <= 0) {
                            addError(codes, messages, PARTITION_SIZE,
                                     "dataPartitions[" + idx + "] (" + sanitize(pId)
                                     + "): maximumSize.value must be a positive integer");
                        } else {
                            long sizeBytes;
                            boolean sizeMulOk;
                            try {
                                sizeBytes = Math.multiplyExact(sizeValue, SIZE_UNIT_BYTES.get(unit));
                                sizeMulOk = true;
                            } catch (ArithmeticException ignored) {
                                sizeBytes = 0;
                                sizeMulOk = false;
                                addError(codes, messages, PARTITION_SIZE,
                                         "dataPartitions[" + idx + "] (" + sanitize(pId)
                                         + "): maximumSize overflows (value too large)");
                            }
                            if (sizeMulOk) {
                            if (sizeBytes >= UINT32_MAX) {
                                addError(codes, messages, PARTITION_SIZE,
                                         "dataPartitions[" + idx + "] (" + sanitize(pId)
                                         + "): maximumSize must be below 2^32 bytes");
                            } else if (sizeBytes > maxPartitionBytes) {
                                long capMb = maxPartitionBytes / SIZE_UNIT_BYTES.get("MB");
                                addError(codes, messages, PARTITION_SIZE,
                                         "dataPartitions[" + idx + "] (" + sanitize(pId)
                                         + "): maximumSize " + sizeValue + " " + unit
                                         + " exceeds the per-partition cap (" + capMb + " MB)");
                            } else {
                                maximumSizeBytes = sizeBytes;
                            }
                            }
                        }
                    }
                }

                // minimumTimeToLive — required; must be a map with valid unit and positive value
                AttributeValue ttlAv = storage.get("minimumTimeToLive");
                if (ttlAv == null || !ttlAv.hasM()) {
                    addError(codes, messages, PARTITION_TTL,
                             "dataPartitions[" + idx + "] (" + sanitize(pId)
                             + "): minimumTimeToLive (map with unit and value) is required");
                } else {
                    Map<String, AttributeValue> ttl = ttlAv.m();
                    String unit = getStr(ttl, "unit");
                    AttributeValue valAv = ttl.get("value");
                    if (!TTL_UNIT_SECONDS.containsKey(unit)) {
                        addError(codes, messages, PARTITION_TTL,
                                 "dataPartitions[" + idx + "] (" + sanitize(pId)
                                 + "): minimumTimeToLive.unit must be HOURS, DAYS, or WEEKS");
                    } else if (valAv == null || valAv.n() == null || !isIntegerN(valAv)) {
                        addError(codes, messages, PARTITION_TTL,
                                 "dataPartitions[" + idx + "] (" + sanitize(pId)
                                 + "): minimumTimeToLive.value must be a positive integer");
                    } else {
                        long ttlValue = toLongSaturating(valAv.n());
                        if (ttlValue <= 0) {
                            addError(codes, messages, PARTITION_TTL,
                                     "dataPartitions[" + idx + "] (" + sanitize(pId)
                                     + "): minimumTimeToLive.value must be a positive integer");
                        } else {
                            long ttlSeconds;
                            boolean ttlMulOk;
                            try {
                                ttlSeconds = Math.multiplyExact(ttlValue, TTL_UNIT_SECONDS.get(unit));
                                ttlMulOk = true;
                            } catch (ArithmeticException ignored) {
                                ttlSeconds = 0;
                                ttlMulOk = false;
                                addError(codes, messages, PARTITION_TTL,
                                         "dataPartitions[" + idx + "] (" + sanitize(pId)
                                         + "): minimumTimeToLive overflows (value too large)");
                            }
                            if (ttlMulOk) {
                            if (ttlSeconds >= UINT32_MAX) {
                                addError(codes, messages, PARTITION_TTL,
                                         "dataPartitions[" + idx + "] (" + sanitize(pId)
                                         + "): minimumTimeToLive exceeds 2^32 seconds");
                            } else {
                                // TT.2: enforce the S&F TTL cap from AgentFeatures
                                long ttlCap = features.maxTimeToLiveSeconds;
                                if (ttlCap <= 0) {
                                    addError(codes, messages, PARTITION_TTL,
                                             "dataPartitions[" + idx + "] (" + sanitize(pId)
                                             + "): minimumTimeToLive refused: the"
                                             + " store_and_forward.max_time_to_live_seconds cap is not configured");
                                } else if (ttlSeconds > ttlCap) {
                                    addError(codes, messages, PARTITION_TTL,
                                             "dataPartitions[" + idx + "] (" + sanitize(pId)
                                             + "): minimumTimeToLive " + ttlSeconds
                                             + " s exceeds the CMS cap of " + ttlCap
                                             + " s (" + java.math.BigDecimal.valueOf(ttlCap)
                                                 .divide(java.math.BigDecimal.valueOf(86_400L),
                                                         new java.math.MathContext(6))
                                                 .stripTrailingZeros().toPlainString()
                                             + " days)");
                                } else {
                                    minimumTtlSecs = ttlSeconds;
                                }
                            }
                            }
                        }
                    }
                }
            }

            // --- uploadOptions ---
            AttributeValue uploadAv = part.get("uploadOptions");
            ConditionAst uploadAst  = null;
            if (uploadAv == null || !uploadAv.hasM()) {
                addError(codes, messages, PARTITION_UPLOAD_MISSING,
                         "dataPartitions[" + idx + "] (" + sanitize(pId)
                         + "): uploadOptions.expression (string) is required");
            } else {
                String uploadExpr = getStr(uploadAv.m(), "expression");
                if (uploadExpr == null) {
                    addError(codes, messages, PARTITION_UPLOAD_MISSING,
                             "dataPartitions[" + idx + "] (" + sanitize(pId)
                             + "): uploadOptions.expression (string) is required");
                } else {
                    // Parse upload condition with the same manifest and catalog as the
                    // collection condition (Critical 2: same grammar, type, signal rules).
                    ConditionAst uAst = ConditionParser.parse(
                            uploadExpr, manifestSignalIds, stringSignalIds, catalogSignalIds);
                    if (uAst.isError()) {
                        addError(codes, messages, uAst.errorCode(),
                                 "dataPartitions[" + idx + "] (" + sanitize(pId)
                                 + ") uploadOptions: " + sanitize(
                                         uAst.errorMessage() != null
                                                 ? uAst.errorMessage()
                                                 : uAst.errorCode()));
                    } else {
                        // Feature gate: custom functions in upload condition (Critical 2)
                        if (!features.customFunctionExamples && treeHasCustomFunctions(uAst)) {
                            addError(codes, messages, FEATURE_CUSTOM_FUNCTION,
                                     "dataPartitions[" + idx + "] (" + sanitize(pId)
                                     + ") uploadOptions: custom functions (math and "
                                     + "multi_rising_edge_trigger) are not enabled in this "
                                     + "deployment's FWE agent (feature custom_function_examples)");
                        } else if (!features.pythonCustomFunctions && treeHasPythonFunction(uAst)) {
                            // Feature gate: python custom functions in upload condition (spec p481 D4)
                            addError(codes, messages, FEATURE_PYTHON_FUNCTION,
                                     "dataPartitions[" + idx + "] (" + sanitize(pId)
                                     + ") uploadOptions: custom_function('python', ...) is not enabled in this "
                                     + "deployment's FWE agent (feature python_custom_functions)");
                        } else {
                            uploadAst = uAst;
                        }
                        // Merge window periods regardless (for cross-expression conflict check)
                        for (Map.Entry<Integer, Set<Integer>> we : uAst.windowPeriods().entrySet()) {
                            mergedWp.computeIfAbsent(we.getKey(), k -> new HashSet<>())
                                    .addAll(we.getValue());
                        }
                    }
                }
            }

            pListOut.add(new ValidatedPartition(pId, storageLocation,
                                                maximumSizeBytes, minimumTtlSecs, uploadAst));
        }

        // --- Cross-expression window period conflict ---
        boolean alreadyConflict = codes.contains(WINDOW_PERIOD_CONFLICT);
        if (!alreadyConflict) {
            for (Map.Entry<Integer, Set<Integer>> e : mergedWp.entrySet()) {
                if (e.getValue().size() > 1) {
                    addError(codes, messages, WINDOW_PERIOD_CONFLICT,
                             "signal " + e.getKey() + " uses different window periods "
                             + new TreeSet<>(e.getValue())
                             + " across the collection and upload conditions");
                    break;
                }
            }
        }

        // --- Campaign name pattern for S&F campaigns ---
        // Refuse when name is absent (Critical: a missing name causes cms:campaign/ ARN)
        if (campaignName == null) {
            addError(codes, messages, PARTITION_NAME_INVALID,
                     "dataPartitions: a campaign name is required for store-and-forward campaigns");
        } else if (!CAMPAIGN_NAME_RE.matcher(campaignName).matches()) {
            addError(codes, messages, PARTITION_NAME_INVALID,
                     "campaign name " + sanitize(campaignName)
                     + " must match [A-Za-z0-9][A-Za-z0-9_.:-]*");
        }

        return validIds;
    }

    // ── Signal options validation ─────────────────────────────────────────────

    private static void validateSignalOptions(
            Map<String, AttributeValue> cs,
            Set<Integer> collectedSignals,
            Map<String, Integer> partitionIndexById,
            Map<Integer, SignalOption> resultOut,
            List<String> codes, List<String> messages,
            AgentFeatures features) {

        AttributeValue soAv = cs.get("signalOptions");
        if (soAv == null) return;
        if (!soAv.hasM()) {
            addError(codes, messages, OPTION_VALUE, "collectionScheme.signalOptions must be a map");
            return;
        }

        // Known per-signal option keys
        final Set<String> KNOWN_SIGNAL_OPT_KEYS = new HashSet<>(Arrays.asList(
                "maxSampleCount", "minimumSamplingIntervalMs", "dataPartitionId"));
        // FWE proto names for signalOptions entries that have canonical D4 names
        final Set<String> RENAMED_SIGNAL_OPT_KEYS = new HashSet<>(Arrays.asList(
                "sampleBufferSize", "minimumSamplePeriodMs"));

        for (Map.Entry<String, AttributeValue> e : soAv.m().entrySet()) {
            String key = e.getKey();

            // Canonical key check: must be a plain decimal integer with no leading zeros,
            // sign or non-ASCII characters (key == String.valueOf(Integer.parseInt(key)))
            int sigInt;
            try {
                sigInt = Integer.parseInt(key);
            } catch (NumberFormatException ex) {
                addError(codes, messages, OPTION_VALUE,
                         "signalOptions key " + sanitize(key)
                         + " is not a valid signal ID (must be a canonical decimal integer)");
                continue;
            }
            if (!String.valueOf(sigInt).equals(key)) {
                addError(codes, messages, OPTION_VALUE,
                         "signalOptions key " + sanitize(key)
                         + " must be in canonical decimal form (e.g. '40', not '040' or '+40')");
                continue;
            }

            if (!collectedSignals.contains(sigInt)) {
                addError(codes, messages, SIGNAL_OPTION_NOT_COLLECTED,
                         "signalOptions: signal " + sigInt + " is not in signalsToCollect");
                continue;
            }

            AttributeValue optsAv = e.getValue();
            if (optsAv == null || !optsAv.hasM()) {
                addError(codes, messages, OPTION_VALUE,
                         "signalOptions[" + key + "] must be an object");
                continue;
            }
            Map<String, AttributeValue> opts = optsAv.m();

            // Check for unknown or renamed keys in the signal options entry
            for (String optKey : opts.keySet()) {
                if (!KNOWN_SIGNAL_OPT_KEYS.contains(optKey)) {
                    if (RENAMED_SIGNAL_OPT_KEYS.contains(optKey)) {
                        addError(codes, messages, OPTION_RENAMED,
                                 "signalOptions[" + key + "]." + optKey
                                 + ": use the FleetWise D4 field name instead (see docs)");
                    } else {
                        addError(codes, messages, "OPTION_UNKNOWN",
                                 "signalOptions[" + key + "]." + optKey
                                 + ": unknown signal option key");
                    }
                }
            }
            // If any unknown/renamed key was found, skip further validation of this entry
            boolean entryHasUnknown = opts.keySet().stream().anyMatch(
                    k -> !KNOWN_SIGNAL_OPT_KEYS.contains(k));
            if (entryHasUnknown) continue;

            int  maxSampleCount            = 1;
            long minimumSamplingIntervalMs = 0L;
            int  dataPartitionIndex        = 0;

            // maxSampleCount
            if (opts.containsKey("maxSampleCount")) {
                AttributeValue mscAv = opts.get("maxSampleCount");
                if (mscAv == null || mscAv.n() == null || !isIntegerN(mscAv)) {
                    addError(codes, messages, OPTION_VALUE,
                             "signalOptions[" + key + "].maxSampleCount must be an integer >= 1");
                } else {
                    long msc = toLongSaturating(mscAv.n());
                    if (msc < 1L) {
                        addError(codes, messages, OPTION_VALUE,
                                 "signalOptions[" + key + "].maxSampleCount must be an integer >= 1");
                    } else if (msc > features.sampleBufferCap) {
                        // 2b spec D7: the cap comes from AgentFeatures (app property fwe.sample_buffer_cap,
                        // set by fwe_telemetry_stack.py from fwe_collection_profiles.yaml). The lake-off
                        // refusal is the API's; this is the backstop for rows written past it.
                        addError(codes, messages, SAMPLE_BUFFER_OVER_CAP,
                                 "signalOptions[" + key + "].maxSampleCount " + msc
                                 + " is above the per-signal cap of " + features.sampleBufferCap);
                        maxSampleCount = (int) Math.min(msc, Integer.MAX_VALUE);
                    } else {
                        maxSampleCount = (int) msc;  // 1 <= msc <= cap: accepted
                    }
                }
            }

            // minimumSamplingIntervalMs
            if (opts.containsKey("minimumSamplingIntervalMs")) {
                AttributeValue msiAv = opts.get("minimumSamplingIntervalMs");
                if (msiAv == null || msiAv.n() == null || !isIntegerN(msiAv)) {
                    addError(codes, messages, OPTION_VALUE,
                             "signalOptions[" + key + "].minimumSamplingIntervalMs must be an integer");
                } else {
                    long msi = toLongSaturating(msiAv.n());
                    if (msi < 0L || msi > 4_294_967_295L) {
                        addError(codes, messages, OPTION_VALUE,
                                 "signalOptions[" + key + "].minimumSamplingIntervalMs "
                                 + msi + " out of range [0, 4294967295]");
                    } else {
                        minimumSamplingIntervalMs = msi;
                    }
                }
            }

            // dataPartitionId: must be a known partition id when partitions exist;
            // refused when dataPartitions is absent (partitionIndexById is empty)
            if (opts.containsKey("dataPartitionId")) {
                if (partitionIndexById.isEmpty()) {
                    addError(codes, messages, PARTITION_SIGNAL_UNKNOWN_ID,
                             "signalOptions[" + key + "].dataPartitionId: no dataPartitions defined");
                } else {
                    String dpid = getStr(opts, "dataPartitionId");
                    if (dpid == null) {
                        addError(codes, messages, PARTITION_SIGNAL_UNKNOWN_ID,
                                 "signalOptions[" + key + "].dataPartitionId must be a string");
                    } else if (!partitionIndexById.containsKey(dpid)) {
                        addError(codes, messages, PARTITION_SIGNAL_UNKNOWN_ID,
                                 "signalOptions[" + key + "].dataPartitionId " + sanitize(dpid)
                                 + " is not a known partition id");
                    } else {
                        dataPartitionIndex = partitionIndexById.get(dpid);
                    }
                }
            }

            resultOut.put(sigInt, new SignalOption(maxSampleCount,
                                                    minimumSamplingIntervalMs,
                                                    dataPartitionIndex));
        }
    }

    // ── SchemeOptions builder ─────────────────────────────────────────────────

    private static SchemeOptions buildSchemeOptions(Map<String, AttributeValue> cs, String type) {
        long    postTriggerMs       = 0L;
        boolean persistAllCollected = false;
        boolean compressCollected   = false;
        int     priority            = 0;

        if ("CONDITION_BASED".equals(type)) {
            AttributeValue ptcdAv = cs.get("postTriggerCollectionDuration");
            if (ptcdAv != null && ptcdAv.n() != null && isIntegerN(ptcdAv)) {
                long v = toLongSaturating(ptcdAv.n());
                if (v >= 0 && v <= 600_000L) postTriggerMs = v;
            }
        }

        String spooling = getStr(cs, "spoolingMode");
        if ("TO_DISK".equals(spooling)) persistAllCollected = true;

        String comp = getStr(cs, "compression");
        if ("SNAPPY".equals(comp)) compressCollected = true;

        AttributeValue prioAv = cs.get("priority");
        if (prioAv != null && prioAv.n() != null && isIntegerN(prioAv)) {
            long pv = toLongSaturating(prioAv.n());
            if (pv >= 0 && pv <= 2_147_483_647L) priority = (int) pv;
        }

        return new SchemeOptions(postTriggerMs, persistAllCollected, compressCollected, priority);
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    /**
     * Returns true if the tree holds a custom_function_examples node ({@code fn} for math
     * functions or {@code mret} for multi_rising_edge_trigger), including inside python args.
     * A python node alone is not one (it has its own gate, {@link #treeHasPythonFunction}).
     */
    private static boolean treeHasCustomFunctions(ConditionAst ast) {
        if (ast == null || ast.isError()) return false;
        return treeHasNodeKey(ast.tree(), "fn") || treeHasNodeKey(ast.tree(), "mret");
    }

    /** Returns true if the tree holds a {@code custom_function('python', ...)} node (spec p481 D4). */
    private static boolean treeHasPythonFunction(ConditionAst ast) {
        if (ast == null || ast.isError()) return false;
        return treeHasNodeKey(ast.tree(), "python");
    }

    /**
     * Walks a parse tree (spec D2 format) and reports whether any node carries {@code key}.
     * Children: and/or lists, not, cmp/arith left/right, fn args, mret pair conditions,
     * python args.
     */
    @SuppressWarnings("unchecked")
    private static boolean treeHasNodeKey(Object node, String key) {
        if (!(node instanceof Map)) return false;
        Map<String, Object> m = (Map<String, Object>) node;
        if (m.containsKey(key)) return true;
        if (m.containsKey("and") || m.containsKey("or")) {
            for (Object c : (List<Object>) m.get(m.containsKey("and") ? "and" : "or")) {
                if (treeHasNodeKey(c, key)) return true;
            }
            return false;
        }
        if (m.containsKey("not")) return treeHasNodeKey(m.get("not"), key);
        if (m.containsKey("cmp") || m.containsKey("arith")) {
            return treeHasNodeKey(m.get("left"), key) || treeHasNodeKey(m.get("right"), key);
        }
        if (m.containsKey("fn")) {
            for (Object a : (List<Object>) m.get("args")) if (treeHasNodeKey(a, key)) return true;
            return false;
        }
        if (m.containsKey("mret")) {
            for (Object p : (List<Object>) m.get("mret")) {
                if (treeHasNodeKey(((List<Object>) p).get(1), key)) return true;
            }
            return false;
        }
        if (m.containsKey("python")) {
            for (Object a : ConditionParser.pythonArgs(m)) if (treeHasNodeKey(a, key)) return true;
            return false;
        }
        return false;
    }

    /**
     * Full stage-4 validation of a single signalsToFetch entry.
     * Errors are added to {@code codesOut}/{@code messagesOut}; warnings to {@code warningsOut}.
     * On the first error for a given entry the method returns immediately.
     */
    private static void validateFetchEntryS4(
            AttributeValue entryAv,
            Set<Integer> manifestSignalIds,
            Set<Integer> stringSignalIds,
            Set<Integer> catalogSignalIds,
            Set<Integer> collectedSignals,
            Set<Integer> seenFetchSignalIds,
            AgentFeatures features,
            List<String> codesOut, List<String> messagesOut,
            List<String> warningsOut,
            Map<Integer, Set<Integer>> fetchWindowPeriodsOut) {

        if (!entryAv.hasM()) {
            addError(codesOut, messagesOut, FETCH_ENTRY_INVALID, "signalsToFetch entry must be a map");
            return;
        }
        Map<String, AttributeValue> m = entryAv.m();

        // 1. Unknown top-level keys
        for (String key : m.keySet()) {
            if (!FETCH_ENTRY_KEYS.contains(key)) {
                addError(codesOut, messagesOut, FETCH_ENTRY_INVALID,
                         "signalsToFetch entry has unknown key: '" + sanitize(key) + "'");
                return;
            }
        }

        // 2. Required: signalId
        AttributeValue sigIdAv = m.get("signalId");
        if (sigIdAv == null || sigIdAv.n() == null || !isIntegerN(sigIdAv)) {
            addError(codesOut, messagesOut, FETCH_ENTRY_INVALID,
                     "signalsToFetch entry: signalId must be an integer");
            return;
        }
        long sigIdLong = toLongSaturating(sigIdAv.n());
        if (sigIdLong < 1L || sigIdLong > Integer.MAX_VALUE) {
            addError(codesOut, messagesOut, FETCH_ENTRY_INVALID,
                     "signalsToFetch entry: signalId out of range: " + sigIdLong);
            return;
        }
        int signalId = (int) sigIdLong;

        // 3. Required: functionName
        AttributeValue fnAv = m.get("functionName");
        if (fnAv == null || fnAv.s() == null) {
            addError(codesOut, messagesOut, FETCH_ENTRY_INVALID,
                     "signalsToFetch entry: functionName (string) is required");
            return;
        }
        String functionName = fnAv.s();

        // 4. Required: params (list)
        AttributeValue paramsAv = m.get("params");
        if (paramsAv == null || !paramsAv.hasL()) {
            addError(codesOut, messagesOut, FETCH_ENTRY_INVALID,
                     "signalsToFetch entry: params (list) is required");
            return;
        }

        // 5. executionFrequencyMs structural validation (including int64 overflow)
        AttributeValue freqAv = m.get("executionFrequencyMs");
        if (freqAv != null) {
            if (freqAv.n() == null || !isIntegerN(freqAv)) {
                addError(codesOut, messagesOut, FETCH_ENTRY_INVALID,
                         "signalsToFetch entry: executionFrequencyMs must be a positive integer");
                return;
            }
            if (new java.math.BigDecimal(freqAv.n()).compareTo(java.math.BigDecimal.valueOf(Long.MAX_VALUE)) > 0) {
                addError(codesOut, messagesOut, FETCH_ENTRY_INVALID,
                         "signalsToFetch entry: executionFrequencyMs exceeds int64 max");
                return;
            }
            long freq = toLongSaturating(freqAv.n());
            if (freq <= 0) {
                addError(codesOut, messagesOut, FETCH_ENTRY_INVALID,
                         "signalsToFetch entry: executionFrequencyMs must be > 0");
                return;
            }
        }

        // 6. maxExecutionCount structural validation (including int64 overflow)
        AttributeValue maxCountAv = m.get("maxExecutionCount");
        if (maxCountAv != null) {
            if (maxCountAv.n() == null || !isIntegerN(maxCountAv)) {
                addError(codesOut, messagesOut, FETCH_ENTRY_INVALID,
                         "signalsToFetch entry: maxExecutionCount must be a non-negative integer");
                return;
            }
            if (new java.math.BigDecimal(maxCountAv.n()).compareTo(java.math.BigDecimal.valueOf(Long.MAX_VALUE)) > 0) {
                addError(codesOut, messagesOut, FETCH_ENTRY_INVALID,
                         "signalsToFetch entry: maxExecutionCount exceeds int64 max");
                return;
            }
            long maxCount = toLongSaturating(maxCountAv.n());
            if (maxCount < 0) {
                addError(codesOut, messagesOut, FETCH_ENTRY_INVALID,
                         "signalsToFetch entry: maxExecutionCount must be >= 0");
                return;
            }
        }

        // 7. functionName must be DTC_QUERY
        if (!"DTC_QUERY".equals(functionName)) {
            addError(codesOut, messagesOut, FETCH_FUNCTION_UNSUPPORTED,
                     "signalsToFetch entry: functionName '" + sanitize(functionName)
                     + "' is not supported; only DTC_QUERY is accepted");
            return;
        }

        // 8. Structural params type check: each param must be N (never S or BOOL for DTC_QUERY positional params)
        // Map/null/other → FETCH_ENTRY_INVALID; S/BOOL → FETCH_PARAMS_INVALID
        for (AttributeValue p : paramsAv.l()) {
            if (p.bool() != null) {
                addError(codesOut, messagesOut, FETCH_PARAMS_INVALID,
                         "signalsToFetch DTC_QUERY: params must not contain booleans");
                return;
            }
            if (p.n() == null && p.s() != null) {
                // String: only allowed at params[3] (DTC filter), handled in per-param validation below
                // For now let it pass the structural check; the per-param check will catch positional violations
                // We just need to flag non-N/S/BOOL
            } else if (p.n() == null && p.s() == null) {
                addError(codesOut, messagesOut, FETCH_ENTRY_INVALID,
                         "signalsToFetch entry: params contains unsupported value type");
                return;
            }
        }

        // 9. Signal must be in the manifest
        if (!manifestSignalIds.contains(signalId)) {
            addError(codesOut, messagesOut, FETCH_SIGNAL_UNDECODABLE,
                     "signalsToFetch signal " + signalId + " is not decodable by this car's manifest");
            return;
        }

        // 10. Signal must be in signalsToCollect
        if (!collectedSignals.contains(signalId)) {
            addError(codesOut, messagesOut, FETCH_SIGNAL_NOT_COLLECTED,
                     "signalsToFetch signal " + signalId + " is not in signalsToCollect");
            return;
        }

        // 11. Signal must be DTC_INFO (string type) — only checked when stringSignalIds is known
        // MUTANT-CHECK-DTCS-INFO: a non-string signal fires FETCH_SIGNAL_NOT_DTC_INFO.
        if (!stringSignalIds.isEmpty() && !stringSignalIds.contains(signalId)) {
            addError(codesOut, messagesOut, FETCH_SIGNAL_NOT_DTC_INFO,
                     "signalsToFetch signal " + signalId
                     + " is not a DTC_INFO (STRING type) signal");
            return;
        }

        // 12. Duplicate signal check
        if (!seenFetchSignalIds.add(signalId)) {
            addError(codesOut, messagesOut, FETCH_SIGNAL_DUPLICATE,
                     "signalsToFetch: signal " + signalId + " appears more than once");
            return;
        }

        // 13. Trigger exclusivity: exactly one of executionFrequencyMs or conditionBased
        boolean hasFreqTrigger = m.containsKey("executionFrequencyMs");
        boolean hasCondTrigger = m.containsKey("conditionBased");
        if (hasFreqTrigger == hasCondTrigger) {
            addError(codesOut, messagesOut, FETCH_TRIGGER_EXCLUSIVE,
                     "signalsToFetch entry: exactly one of executionFrequencyMs or conditionBased is required");
            return;
        }

        // 14. conditionBased feature gate and validation
        if (hasCondTrigger) {
            if (!features.conditionBasedFetch) {
                addError(codesOut, messagesOut, FEATURE_CONDITION_BASED_FETCH,
                         "signalsToFetch entry: conditionBased trigger requires feature condition_based_fetch");
                return;
            }
            AttributeValue cbAv = m.get("conditionBased");
            if (!cbAv.hasM()) {
                addError(codesOut, messagesOut, FETCH_ENTRY_INVALID,
                         "signalsToFetch entry: conditionBased must be a map");
                return;
            }
            Map<String, AttributeValue> cb = cbAv.m();
            // Unknown keys inside conditionBased
            for (String key : cb.keySet()) {
                if (!"conditionExpression".equals(key) && !"triggerMode".equals(key)) {
                    addError(codesOut, messagesOut, FETCH_ENTRY_INVALID,
                             "signalsToFetch entry: conditionBased has unknown key: '" + sanitize(key) + "'");
                    return;
                }
            }
            // conditionExpression is required
            String condExpr = getStr(cb, "conditionExpression");
            if (condExpr == null) {
                addError(codesOut, messagesOut, FETCH_ENTRY_INVALID,
                         "signalsToFetch entry: conditionBased.conditionExpression (string) is required");
                return;
            }
            // Length limit: at most 400 characters
            if (condExpr.length() > 400) {
                addError(codesOut, messagesOut, FETCH_CONDITION_TOO_LONG,
                         "signalsToFetch entry: conditionBased.conditionExpression exceeds 400 characters");
                return;
            }
            // triggerMode: RISING_EDGE (default) or ALWAYS
            String trigMode = "RISING_EDGE";
            AttributeValue tmAv = cb.get("triggerMode");
            if (tmAv != null) {
                if (tmAv.s() == null) {
                    addError(codesOut, messagesOut, FETCH_TRIGGER_MODE,
                             "signalsToFetch entry: conditionBased.triggerMode must be RISING_EDGE or ALWAYS");
                    return;
                }
                trigMode = tmAv.s();
                if (!"RISING_EDGE".equals(trigMode) && !"ALWAYS".equals(trigMode)) {
                    addError(codesOut, messagesOut, FETCH_TRIGGER_MODE,
                             "signalsToFetch entry: conditionBased.triggerMode must be RISING_EDGE or ALWAYS, got: '"
                             + sanitize(trigMode) + "'");
                    return;
                }
            }
            // Parse condition expression (pass catalogSignalIds for CONDITION_SIGNAL_UNKNOWN)
            ConditionAst fetchAst = ConditionParser.parse(condExpr, manifestSignalIds,
                                                           stringSignalIds, catalogSignalIds);
            if (fetchAst.isError()) {
                String errCode = fetchAst.errorCode();
                // multi_rising_edge_trigger is not allowed in fetch conditions
                if (condExpr.contains("multi_rising_edge_trigger")) {
                    addError(codesOut, messagesOut, FETCH_CONDITION_FUNCTION,
                             "signalsToFetch entry: multi_rising_edge_trigger is not allowed in fetch conditions");
                } else {
                    addError(codesOut, messagesOut, errCode,
                             "signalsToFetch conditionBased: "
                             + (fetchAst.errorMessage() != null ? fetchAst.errorMessage() : errCode));
                }
                return;
            }
            // Check for mret (multi_rising_edge_trigger) in the parsed tree
            // MUTANT-CHECK-MRET: mret in tree → FETCH_CONDITION_FUNCTION (not ok)
            if (fetchAst.toTreeJson().contains("\"mret\":")) {
                addError(codesOut, messagesOut, FETCH_CONDITION_FUNCTION,
                         "signalsToFetch entry: multi_rising_edge_trigger is not allowed in fetch conditions");
                return;
            }
            // W1: Feature gate: custom functions in fetch condition (parity with collection condition)
            // MUTANT-CHECK-W1-CUSTOM: without this gate, custom-function fetch conditions pass ✓
            if (!features.customFunctionExamples && treeHasCustomFunctions(fetchAst)) {
                addError(codesOut, messagesOut, FEATURE_CUSTOM_FUNCTION,
                         "signalsToFetch conditionBased: custom functions (math and "
                         + "multi_rising_edge_trigger) are not enabled in this deployment's FWE agent "
                         + "(feature custom_function_examples)");
                return;
            }
            // Feature gate: python custom functions in fetch condition (spec p481 D4)
            if (!features.pythonCustomFunctions && treeHasPythonFunction(fetchAst)) {
                addError(codesOut, messagesOut, FEATURE_PYTHON_FUNCTION,
                         "signalsToFetch conditionBased: custom_function('python', ...) is not enabled in this "
                         + "deployment's FWE agent (feature python_custom_functions)");
                return;
            }
            // W1: OBD/SOME/IP signal range checks in fetch condition (parity with collection condition)
            // MUTANT-CHECK-W1-OBD: without this gate, OBD signals in fetch conditions pass ✓
            for (int sigId : fetchAst.signalIds()) {
                if (isObdSignal(sigId) && !features.obdPids) {
                    addError(codesOut, messagesOut, FEATURE_OBD_PIDS,
                             "signalsToFetch conditionBased signal " + sigId
                             + " is an OBD signal (ranges 1000–1255, 2000–6095); feature obd_pids is not enabled");
                    return;
                }
                if (sigId >= 1300 && sigId <= 1346 && !features.someipCollection) {
                    addError(codesOut, messagesOut, FEATURE_SOMEIP_COLLECTION,
                             "signalsToFetch conditionBased signal " + sigId
                             + " is a SOME/IP signal (range 1300–1346); feature someip_collection is not enabled");
                    return;
                }
            }
            // W4: collect fetch condition window periods for cross-expression conflict check
            for (Map.Entry<Integer, Set<Integer>> we : fetchAst.windowPeriods().entrySet()) {
                fetchWindowPeriodsOut.computeIfAbsent(we.getKey(), k -> new HashSet<>())
                        .addAll(we.getValue());
            }
            // ALWAYS trigger → warning FETCH_ALWAYS_INTERVAL
            // MUTANT-CHECK-ALWAYS: inverting ALWAYS/RISING_EDGE makes this check not fire → test catches it
            if ("ALWAYS".equals(trigMode)) {
                warningsOut.add(FETCH_ALWAYS_INTERVAL);
            }
        }

        // 15–20. DTC_QUERY params validation (count and per-param rules)
        List<AttributeValue> params = paramsAv.l();
        if (params.size() < 3 || params.size() > 5) {
            addError(codesOut, messagesOut, FETCH_PARAMS_INVALID,
                     "signalsToFetch DTC_QUERY: params must have 3–5 elements, got " + params.size());
            return;
        }
        // params[0]: target — integer (-1 or 0..0xFFFFFFFF), not string/bool/fractional
        {
            AttributeValue p0 = params.get(0);
            if (p0.n() == null || !isIntegerN(p0)) {
                addError(codesOut, messagesOut, FETCH_PARAMS_INVALID,
                         "signalsToFetch DTC_QUERY: params[0] (target) must be an integer (-1 or 0..4294967295)");
                return;
            }
            long target = toLongSaturating(p0.n());
            if (target != -1L && (target < 0L || target > 0xFFFFFFFFL)) {
                addError(codesOut, messagesOut, FETCH_PARAMS_INVALID,
                         "signalsToFetch DTC_QUERY: params[0] (target) must be -1 or 0..4294967295, got " + target);
                return;
            }
        }
        // params[1]: sub-function — integer 2, 4, or 6
        {
            AttributeValue p1 = params.get(1);
            if (p1.n() == null || !isIntegerN(p1)) {
                addError(codesOut, messagesOut, FETCH_PARAMS_INVALID,
                         "signalsToFetch DTC_QUERY: params[1] (sub-function) must be an integer (2, 4, or 6)");
                return;
            }
            long sf = toLongSaturating(p1.n());
            if (sf != 2L && sf != 4L && sf != 6L) {
                addError(codesOut, messagesOut, FETCH_PARAMS_INVALID,
                         "signalsToFetch DTC_QUERY: params[1] (sub-function) must be 2, 4, or 6, got " + sf);
                return;
            }
        }
        // params[2]: status mask — integer (-1 or 0x01..0xFE)
        {
            AttributeValue p2 = params.get(2);
            if (p2.n() == null || !isIntegerN(p2)) {
                addError(codesOut, messagesOut, FETCH_PARAMS_INVALID,
                         "signalsToFetch DTC_QUERY: params[2] (status mask) must be an integer (-1 or 1..254)");
                return;
            }
            long mask = toLongSaturating(p2.n());
            if (mask != -1L && (mask < 1L || mask > 0xFEL)) {
                addError(codesOut, messagesOut, FETCH_PARAMS_INVALID,
                         "signalsToFetch DTC_QUERY: params[2] (status mask) must be -1 or 1..254, got " + mask);
                return;
            }
        }
        // params[3] (optional): DTC string — must be a string
        if (params.size() >= 4) {
            AttributeValue p3 = params.get(3);
            if (p3.s() == null) {
                addError(codesOut, messagesOut, FETCH_PARAMS_INVALID,
                         "signalsToFetch DTC_QUERY: params[3] (DTC filter) must be a string");
                return;
            }
        }
        // params[4] (optional): record number — integer 0..0xFF
        if (params.size() >= 5) {
            AttributeValue p4 = params.get(4);
            if (p4.n() == null || !isIntegerN(p4)) {
                addError(codesOut, messagesOut, FETCH_PARAMS_INVALID,
                         "signalsToFetch DTC_QUERY: params[4] (record number) must be an integer 0..255");
                return;
            }
            long recNum = toLongSaturating(p4.n());
            if (recNum < 0L || recNum > 0xFFL) {
                addError(codesOut, messagesOut, FETCH_PARAMS_INVALID,
                         "signalsToFetch DTC_QUERY: params[4] (record number) must be 0..255, got " + recNum);
                return;
            }
        }
        // Entry is valid — signalId was already added to seenFetchSignalIds at step 12.
    }

    /**
     * Validates a single signalsToFetch entry map (backward-compat stage-1 path).
     * Updated for stage-4: refuses BOOL and STRING params → {@link #FETCH_PARAMS_INVALID}.
     */
        @Deprecated
    private static String validateFetchEntry(AttributeValue entryAv,
                                              Set<Integer> manifestSignalIds) {
        Map<String, AttributeValue> m = entryAv.m();
        if (m == null) return FETCH_ENTRY_INVALID;

        for (String key : m.keySet()) {
            if (!FETCH_ENTRY_KEYS.contains(key)) return FETCH_ENTRY_INVALID;
        }

        AttributeValue sigIdAv = m.get("signalId");
        if (sigIdAv == null || sigIdAv.n() == null) return FETCH_ENTRY_INVALID;

        AttributeValue fnAv = m.get("functionName");
        if (fnAv == null || fnAv.s() == null) return FETCH_ENTRY_INVALID;

        AttributeValue paramsAv = m.get("params");
        if (paramsAv == null || !paramsAv.hasL()) return FETCH_ENTRY_INVALID;

        for (AttributeValue p : paramsAv.l()) {
            if (p.bool() != null || (p.n() == null && p.s() != null)) {
                // Stage-4 F2 type amendment: BOOL and pure-string params are refused
                // MUTANT-CHECK-PARAMS-TYPE: accepting bool/string here would break FETCH_PARAMS_INVALID
                return FETCH_PARAMS_INVALID;
            }
            if (p.n() == null && p.s() == null && p.bool() == null) {
                return FETCH_ENTRY_INVALID;
            }
        }

        AttributeValue freqAv = m.get("executionFrequencyMs");
        if (freqAv != null) {
            if (freqAv.n() == null || !isIntegerN(freqAv)) return FETCH_ENTRY_INVALID;
            long freq = toLongSaturating(freqAv.n());
            if (freq <= 0 || new BigDecimal(freqAv.n()).compareTo(BigDecimal.valueOf(Long.MAX_VALUE)) > 0) {
                return FETCH_ENTRY_INVALID;
            }
        }

        AttributeValue maxCountAv = m.get("maxExecutionCount");
        if (maxCountAv != null) {
            if (maxCountAv.n() == null || !isIntegerN(maxCountAv)) return FETCH_ENTRY_INVALID;
            long maxCount = toLongSaturating(maxCountAv.n());
            if (maxCount < 0 || new BigDecimal(maxCountAv.n()).compareTo(BigDecimal.valueOf(Long.MAX_VALUE)) > 0) {
                return FETCH_ENTRY_INVALID;
            }
        }

        if (!isIntegerN(sigIdAv)) return FETCH_ENTRY_INVALID;
        long sigId = toLongSaturating(sigIdAv.n());
        if (sigId < 1L || sigId > Integer.MAX_VALUE) return FETCH_ENTRY_INVALID;
        if (!manifestSignalIds.contains((int) sigId)) {
            return FETCH_SIGNAL_UNDECODABLE;
        }

        return null;
    }

    /**
     * Extracts a {@link ParsedCondition} from an AST when the tree is exactly
     * {@code signal(id) OP const}, so that {@link CampaignSyncProcessor} can
     * read it until T4.1.  Returns {@code null} for all other tree shapes.
     */
    @SuppressWarnings("unchecked")
    private static ParsedCondition simpleConditionFrom(ConditionAst ast) {
        if (ast == null || ast.isError()) return null;
        String treeJson = ast.toTreeJson();
        try {
            com.fasterxml.jackson.databind.ObjectMapper om =
                    new com.fasterxml.jackson.databind.ObjectMapper();
            com.fasterxml.jackson.databind.JsonNode root = om.readTree(treeJson);
            if (!root.has("cmp") || !root.has("left") || !root.has("right")) return null;
            com.fasterxml.jackson.databind.JsonNode left  = root.get("left");
            com.fasterxml.jackson.databind.JsonNode right = root.get("right");
            if (!left.has("signal") || !right.has("const")) return null;
            int    sigId = left.get("signal").intValue();
            String op    = root.get("cmp").asText();
            double val   = right.get("const").doubleValue();
            if (!Double.isFinite(val)) return null;
            return new ParsedCondition(sigId, op, val);
        } catch (Exception e) {
            return null;
        }
    }

    /**
     * True iff the N attribute exists and its numeric value is an exact integer.
     */
    static boolean isIntegerN(AttributeValue av) {
        if (av == null || av.n() == null) return false;
        try {
            BigDecimal bd = new BigDecimal(av.n());
            return bd.stripTrailingZeros().scale() <= 0;
        } catch (NumberFormatException e) {
            return false;
        }
    }

    /**
     * Integral DynamoDB N value as a long, saturating at Long.MIN/MAX_VALUE.
     */
    static long toLongSaturating(String n) {
        BigDecimal bd = new BigDecimal(n);
        if (bd.compareTo(BigDecimal.valueOf(Long.MAX_VALUE)) > 0) return Long.MAX_VALUE;
        if (bd.compareTo(BigDecimal.valueOf(Long.MIN_VALUE)) < 0) return Long.MIN_VALUE;
        return bd.longValueExact();
    }

    private static String getStr(Map<String, AttributeValue> m, String key) {
        AttributeValue av = m.get(key);
        return (av != null) ? av.s() : null;
    }

    private static void addError(List<String> codes, List<String> messages,
                                  String code, String message) {
        codes.add(code);
        messages.add(sanitize(message));
    }

    /**
     * Escape control characters and bound the length so crafted row values
     * can't forge log lines.
     */
    static String sanitize(String message) {
        StringBuilder sb = new StringBuilder(Math.min(message.length(), 300));
        for (int i = 0; i < message.length() && sb.length() < 300; i++) {
            char c = message.charAt(i);
            if (c < 0x20 || c == 0x7f) sb.append(String.format("\\u%04x", (int) c));
            else sb.append(c);
        }
        return sb.toString();
    }

    /**
     * Signal IDs named by {@code collectionScheme.signalOptions} keys or {@code signalsToFetch[].signalId}
     * (best effort: malformed entries are skipped here and reported by their own checks).
     */
    /**
     * Every signal ID that any {@code conditionExpression} or {@code expression} string under
     * {@code av} names (collection, fetch and upload conditions), by the real parser. Unparsable
     * expressions are skipped: their own checks refuse them.
     */
    static void conditionIdsAnywhere(AttributeValue av, Set<Integer> out) {
        if (av == null) return;
        if (av.hasM()) conditionIdsAnywhere(av.m(), out);
        else if (av.hasL()) for (AttributeValue e : av.l()) conditionIdsAnywhere(e, out);
    }

    static void conditionIdsAnywhere(Map<String, AttributeValue> m, Set<Integer> out) {
        for (Map.Entry<String, AttributeValue> e : m.entrySet()) {
            AttributeValue v = e.getValue();
            if (v == null) continue;
            String k = e.getKey();
            if (("conditionExpression".equals(k) || "expression".equals(k)) && v.s() != null) {
                ConditionAst ast = ConditionParser.parse(v.s(), Collections.emptySet(),
                                                         Collections.emptySet());
                if (!ast.isError()) out.addAll(ast.signalIds());
            } else {
                conditionIdsAnywhere(v, out);
            }
        }
    }

    /**
     * Adds a SIGNAL_HELD error for each {@link #HELD_SIGNALS} ID the row names: signalsToCollect
     * (as written in {@code rawCollected} and after conversion in {@code collected}),
     * signalOptions keys, signalsToFetch signal IDs, and every condition expression.
     */
    static void addHeldSignalErrors(Map<String, AttributeValue> row, Map<String, AttributeValue> cs,
                                    Set<Integer> rawCollected, Set<Integer> collected,
                                    List<String> codes, List<String> messages) {
        Set<Integer> named = new TreeSet<>(collected);
        named.addAll(rawCollected);
        named.addAll(idsNamedOutsideCollect(cs, row.get("signalsToFetch")));
        conditionIdsAnywhere(row, named);
        for (int sid : named) {
            String why = HELD_SIGNALS.get(sid);
            if (why != null) {
                addError(codes, messages, SIGNAL_HELD,
                         "signal " + sid + " is on hold (" + why + "): remove it from signalsToCollect, "
                         + "signalOptions, signalsToFetch and every condition");
            }
        }
    }

    static Set<Integer> idsNamedOutsideCollect(Map<String, AttributeValue> cs, AttributeValue stfAv) {
        Set<Integer> out = new HashSet<>();
        AttributeValue soAv = cs.get("signalOptions");
        if (soAv != null && soAv.hasM()) {
            for (String k : soAv.m().keySet()) {
                try { out.add(Integer.parseInt(k)); } catch (NumberFormatException ignored) { }
            }
        }
        if (stfAv != null && stfAv.hasL()) {
            for (AttributeValue e : stfAv.l()) {
                if (e == null || !e.hasM()) continue;
                AttributeValue s = e.m().get("signalId");
                if (s == null || s.n() == null) continue;
                try { out.add(Integer.parseInt(s.n())); } catch (NumberFormatException ignored) { }
            }
        }
        return out;
    }

    /**
     * Spec D10 conversion for one signalsToCollect entry (prompt 263): a retired ID becomes its
     * canonical only when this manifest cannot decode the retired ID and can decode the canonical.
     * A pre-VSS manifest (which still decodes the retired ID, e.g. after a pointer rollback) keeps
     * the ID as written, and a canonical the manifest can't decode gains nothing from conversion.
     */
    static int convertRetired(int raw, Set<Integer> manifestSignalIds) {
        Integer canon = RetiredSignalIds.MAP.get(raw);
        if (canon == null || manifestSignalIds.contains(raw) || !manifestSignalIds.contains(canon)) {
            return raw;
        }
        return canon;
    }

    /** Early return before signals are processed — duplicates/normalized/partitions are empty. */
    private static ValidationResult earlyResult(List<String> codes, List<String> messages,
                                                 ParsedCondition condition) {
        return new ValidationResult(codes, messages, condition, null,
                                    Collections.emptyList(),
                                    Collections.emptyList(),
                                    Collections.emptyList(),
                                    Collections.emptyMap(),
                                    Collections.emptyList(),
                                    SchemeOptions.EMPTY,
                                    Collections.emptyList(),
                                    false);
    }

    // ── Deprecated methods kept for reference ────────────────────────────────

    /**
     * @deprecated not used in stage 2a validation; compound conditions are now accepted.
     */
    @Deprecated
    static boolean isCompound(String expr) {
        if (COMPOUND_KEYWORDS_PAT.matcher(expr).find()) return true;
        if (expr.contains("&&") || expr.contains("||")) return true;
        int idx   = 0;
        int count = 0;
        while ((idx = expr.indexOf("signal(", idx)) >= 0) {
            count++;
            if (count > 1) return true;
            idx++;
        }
        return false;
    }
    private static final java.util.regex.Pattern COMPOUND_KEYWORDS_PAT =
            java.util.regex.Pattern.compile("\\b(AND|OR|NOT)\\b");

}
