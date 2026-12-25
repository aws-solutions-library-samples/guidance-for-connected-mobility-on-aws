// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.io.Serializable;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.meridian.ota.v1.OtaInventory;
import com.meridian.ota.v1.TargetInventory;

import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

/** Records flowing between the OTA sync app's operators, and their parsers. */
public final class OtaSyncRecords {

    private static final ObjectMapper MAPPER = new ObjectMapper();

    private OtaSyncRecords() {
    }

    /** The IoT thing name of {@code vin}. CMS names OTA things by VIN today; this is the one place to change that. */
    public static String thingNameFor(String vin) {
        return vin;
    }

    /** The VIN of IoT thing {@code thingName} (inverse of {@link #thingNameFor}). */
    public static String vinFor(String thingName) {
        return thingName;
    }

    // ---------------------------------------------------------------- car events

    /** A checkin or an inventory report from one car, keyed by VIN. */
    @org.apache.flink.api.common.typeinfo.TypeInfo(OtaTypes.Factory.class)
    public static final class CarEvent implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String vin;
        /** Null for a checkin. targetId -> installed software version for an inventory. */
        public final Map<String, String> installed;
        /** Checkin {@code ts} (epoch ms); 0 for an inventory. */
        public final long checkinMs;

        CarEvent(String vin, Map<String, String> installed, long checkinMs) {
            this.vin = vin;
            this.installed = installed;
            this.checkinMs = checkinMs;
        }

        public static CarEvent checkin(String vin, long checkinMs) {
            return new CarEvent(vin, null, checkinMs);
        }

        public static CarEvent inventory(String vin, Map<String, String> installed) {
            return new CarEvent(vin, Collections.unmodifiableMap(new HashMap<>(installed)), 0L);
        }

        public boolean isInventory() {
            return installed != null;
        }
    }

    /**
     * Parses a {@code fw-checkin} record (the IoT rule's JSON wrapper {@code {thingName, ts, data}}, as
     * CampaignSyncProcessor reads it). Returns null for a record without a thing name, a {@code ts} or valid JSON.
     */
    public static CarEvent parseCheckin(String json) {
        if (json == null) {
            return null;
        }
        try {
            JsonNode w = MAPPER.readTree(json);
            String thing = w.path("thingName").asText("");
            long ts = w.path("ts").asLong(0);
            if (thing.isEmpty() || "N/A".equals(thing) || ts <= 0) {
                return null;
            }
            return CarEvent.checkin(vinFor(thing), ts);
        } catch (Exception e) {
            return null;
        }
    }

    /** Parses an {@code ota-inventory} record (key = thing name, value = {@code OtaInventory}); null if malformed. */
    public static CarEvent parseInventory(byte[] key, byte[] value) {
        if (key == null || key.length == 0 || value == null) {
            return null;
        }
        try {
            OtaInventory inv = OtaInventory.parseFrom(value);
            Map<String, String> installed = new HashMap<>();
            for (TargetInventory t : inv.getTargetsList()) {
                installed.put(t.getTargetId(), t.getSoftwareVersion());
            }
            return CarEvent.inventory(vinFor(new String(key, java.nio.charset.StandardCharsets.UTF_8)), installed);
        } catch (Exception | StackOverflowError e) {
            return null;
        }
    }

    // ------------------------------------------------------------------ control

    /** One {@code ota-control} record (D7, D30). */
    @org.apache.flink.api.common.typeinfo.TypeInfo(OtaTypes.Factory.class)
    public static final class Control implements Serializable {
        private static final long serialVersionUID = 1L;
        public static final String WAVE_OPENED = "WaveOpened";
        public static final String WAVE_HALTED = "WaveHalted";
        public static final String WAVE_READY = "WaveReady";
        public static final String COHORT_UPDATED = "CohortUpdated";
        public static final String CAMPAIGN_CANCELLED = "CampaignCancelled";

        public final String type;
        public final String campaignId;
        /** -1 for {@code CampaignCancelled}. */
        public final int wave;
        public final long issuedAtMs;
        public final long decidedAtMs;
        public final long holdIssuedAtMs;
        /** {@code WaveOpened} only: base64 {@code SignedWaveAuthorization}. */
        public final String signedAuthorization;
        /**
         * {@code WaveHalted} only: admitted cars not yet activating, as the status app lists them
         * ({@code OtaStatusRecords.waveHalted}); each gets a {@code HOLD} from the sync app. Never null.
         */
        public final List<String> holdVins;

        public Control(String type, String campaignId, int wave, long issuedAtMs, long decidedAtMs,
                long holdIssuedAtMs, String signedAuthorization) {
            this(type, campaignId, wave, issuedAtMs, decidedAtMs, holdIssuedAtMs, signedAuthorization,
                    Collections.<String>emptyList());
        }

        public Control(String type, String campaignId, int wave, long issuedAtMs, long decidedAtMs,
                long holdIssuedAtMs, String signedAuthorization, List<String> holdVins) {
            this.type = type;
            this.campaignId = campaignId;
            this.wave = wave;
            this.issuedAtMs = issuedAtMs;
            this.decidedAtMs = decidedAtMs;
            this.holdIssuedAtMs = holdIssuedAtMs;
            this.signedAuthorization = signedAuthorization;
            this.holdVins = holdVins == null ? Collections.<String>emptyList()
                    : Collections.unmodifiableList(new ArrayList<>(holdVins));
        }

        /** The compacted-topic key of this record (D30). */
        public String key() {
            switch (type) {
                case WAVE_OPENED:
                    return waveKey(campaignId, wave) + "#OPEN";
                case WAVE_HALTED:
                    return waveKey(campaignId, wave) + "#HALT";
                case WAVE_READY:
                    return waveKey(campaignId, wave) + "#READY";
                case CAMPAIGN_CANCELLED:
                    return campaignId + "#CANCEL";
                default:
                    return campaignId + "#COHORT";
            }
        }

        /** The time "latest" is measured by for this record's key (D30). */
        public long latestTime() {
            return WAVE_HALTED.equals(type) ? holdIssuedAtMs : issuedAtMs;
        }
    }

    /** {@code <campaignId>#<wave>}: the wave-admission key. */
    public static String waveKey(String campaignId, int wave) {
        return campaignId + "#" + wave;
    }

    /**
     * True when {@code vin} can name a car in an offer: non-empty, printable ASCII without space, and a single MQTT
     * topic level (no {@code / + #}). The union of {@link OtaOfferIds#of} and {@link OtaOfferSink#topicFor}'s rules,
     * checked at parse time so a malformed control record or assignment can never throw inside an operator.
     *
     * <p>One rule with {@code services/ota}'s cohort check (review cycle 2, W2): the cohort refuses ({@code
     * INVALID_VIN}) any VIN that is not a single MQTT topic level before the wave's {@code vin_merkle_root} is
     * signed, so no VIN this method drops can be a leaf of a signed tree. Keep the two in step.
     */
    public static boolean validVin(String vin) {
        if (vin == null || vin.isEmpty()) {
            return false;
        }
        for (int i = 0; i < vin.length(); i++) {
            char c = vin.charAt(i);
            if (c < 0x21 || c > 0x7e || c == '/' || c == '+' || c == '#') {
                return false;
            }
        }
        return true;
    }

    /** Counts nothing: for parse calls outside an operator (tests, tools). */
    private static final OtaMetrics UNCOUNTED = new OtaMetrics() {
        private static final long serialVersionUID = 1L;

        @Override
        public void inc(String name) {
        }

        @Override
        public void record(String name, long value) {
        }
    };

    /** Parses an {@code ota-control} JSON record; null for an unknown type or a missing required field. */
    public static Control parseControl(String json) {
        return parseControl(json, UNCOUNTED);
    }

    /**
     * As {@link #parseControl(String)}; a {@code holdVins} entry failing {@link #validVin} is dropped and counted as
     * {@link OtaSyncMetrics#CONTROL_VIN_DROPPED} in {@code metrics}.
     */
    public static Control parseControl(String json, OtaMetrics metrics) {
        if (json == null) {
            return null;
        }
        try {
            JsonNode n = MAPPER.readTree(json);
            String type = n.path("type").asText("");
            String cid = n.path("campaignId").asText("");
            if (cid.isEmpty()) {
                return null;
            }
            int wave = n.path("wave").asInt(-1);
            long issued = n.path("issuedAtMs").asLong(0);
            switch (type) {
                case Control.WAVE_OPENED: {
                    String auth = n.path("signedAuthorization").asText("");
                    if (wave < 0 || issued <= 0 || auth.isEmpty()) {
                        return null;
                    }
                    return new Control(type, cid, wave, issued, 0, 0, auth);
                }
                case Control.WAVE_HALTED: {
                    long decided = n.path("decidedAtMs").asLong(0);
                    long hold = n.path("holdIssuedAtMs").asLong(0);
                    if (wave < 0 || decided <= 0 || hold <= 0) {
                        return null;
                    }
                    List<String> holdVins = new ArrayList<>();
                    for (JsonNode v : n.path("holdVins")) {
                        String vin = v.asText("");
                        if (validVin(vin)) {
                            holdVins.add(vin);
                        } else {
                            metrics.inc(OtaSyncMetrics.CONTROL_VIN_DROPPED);
                        }
                    }
                    return new Control(type, cid, wave, 0, decided, hold, null, holdVins);
                }
                case Control.CAMPAIGN_CANCELLED:
                    // Its issuedAtMs is every CANCEL's issued_at_ms, which must be positive: a record without one
                    // would throw in the wave stage on every replay (crash loop), so it is refused here.
                    if (issued <= 0) {
                        return null;
                    }
                    return new Control(type, cid, wave, issued, 0, 0, null);
                case Control.WAVE_READY:
                case Control.COHORT_UPDATED:
                    return new Control(type, cid, wave, issued, 0, 0, null);
                default:
                    return null;
            }
        } catch (Exception e) {
            return null;
        }
    }

    // ---------------------------------------------------------------- campaigns

    /** {@code ota-campaigns} status of a campaign that admits cars. */
    public static final String STATUS_RUNNING = "RUNNING";
    /** {@code ota-campaigns} status after a system or operator halt; its rows are kept for checkin HOLDs only. */
    public static final String STATUS_HALTED = "HALTED";
    /**
     * Set on a stored row the refresh no longer lists while a halt for it is stored: kept for checkin HOLDs only
     * (D27 W1, D30), never admits.
     */
    public static final String STATUS_GONE = "GONE";

    /**
     * A RUNNING or HALTED {@code ota-campaigns} row plus its S3 VIN-to-wave assignment, as the backstop refresh reads
     * it. Only a RUNNING row admits; any other status is kept for checkin {@code HOLD} evaluation only.
     */
    @org.apache.flink.api.common.typeinfo.TypeInfo(OtaTypes.Factory.class)
    public static final class CampaignRow implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String campaignId;
        /** Null when the row lacks a field an offer needs; such a campaign admits nothing (fail closed). */
        public final OtaOfferBuilder.CampaignContent content;
        public final Map<String, String> fromVersions;
        /** wave -> size. */
        public final Map<Integer, Integer> waveSizes;
        /** wave -> VINs in assignment order. */
        public final Map<Integer, List<String>> waveVins;
        public final boolean includeLateJoiners;
        /** Campaign admission rate, or 0 for "use the global cap". */
        public final double ratePerSecond;
        public final long signalFreshnessMs;
        public final boolean hasInstallWindow;
        /** The row's {@code status}; never null ({@code ""} when the item had none, which admits nothing). */
        public final String status;

        /** A RUNNING row. */
        public CampaignRow(String campaignId, OtaOfferBuilder.CampaignContent content,
                Map<String, String> fromVersions, Map<Integer, Integer> waveSizes,
                Map<Integer, List<String>> waveVins, boolean includeLateJoiners, double ratePerSecond,
                long signalFreshnessMs, boolean hasInstallWindow) {
            this(campaignId, content, fromVersions, waveSizes, waveVins, includeLateJoiners, ratePerSecond,
                    signalFreshnessMs, hasInstallWindow, STATUS_RUNNING);
        }

        public CampaignRow(String campaignId, OtaOfferBuilder.CampaignContent content,
                Map<String, String> fromVersions, Map<Integer, Integer> waveSizes,
                Map<Integer, List<String>> waveVins, boolean includeLateJoiners, double ratePerSecond,
                long signalFreshnessMs, boolean hasInstallWindow, String status) {
            this.status = status == null ? "" : status;
            this.campaignId = campaignId;
            this.content = content;
            this.fromVersions = fromVersions;
            this.waveSizes = waveSizes;
            this.waveVins = waveVins;
            this.includeLateJoiners = includeLateJoiners;
            this.ratePerSecond = ratePerSecond;
            this.signalFreshnessMs = signalFreshnessMs;
            this.hasInstallWindow = hasInstallWindow;
        }

        /** True only for a RUNNING row: the one status that admits cars. */
        public boolean isRunning() {
            return STATUS_RUNNING.equals(status);
        }

        /** This row with {@code status} replaced. */
        public CampaignRow withStatus(String newStatus) {
            return new CampaignRow(campaignId, content, fromVersions, waveSizes, waveVins, includeLateJoiners,
                    ratePerSecond, signalFreshnessMs, hasInstallWindow, newStatus);
        }

        /** VIN -> wave over every wave's assignment. */
        public Map<String, Integer> assignment() {
            Map<String, Integer> out = new HashMap<>();
            for (Map.Entry<Integer, List<String>> e : waveVins.entrySet()) {
                for (String vin : e.getValue()) {
                    out.put(vin, e.getKey());
                }
            }
            return out;
        }

        /** The wave's size, defaulting to its assignment's size. */
        public int waveSize(int wave) {
            Integer size = waveSizes.get(wave);
            if (size != null) {
                return size;
            }
            List<String> vins = waveVins.get(wave);
            return vins == null ? 0 : vins.size();
        }
    }

    /**
     * Builds a {@link CampaignRow} from a DynamoDB {@code ota-campaigns} item and the per-wave assignment lists.
     * {@code manifestUrlHost} is the row's own {@code manifestUrlHost}, used verbatim (the OTA API stores it from the
     * release); a row without a non-empty one has no content and admits nothing (no job-level fallback host).
     */
    public static CampaignRow campaignFromItem(Map<String, AttributeValue> item, Map<Integer, List<String>> waveVins,
            long defaultSignalFreshnessMs) {
        String cid = s(item, "campaignId");
        Map<Integer, Integer> sizes = new HashMap<>();
        AttributeValue waves = item.get("waves");
        if (waves != null && waves.hasL()) {
            for (AttributeValue w : waves.l()) {
                if (w.hasM() && w.m().containsKey("wave")) {
                    int n = Integer.parseInt(w.m().get("wave").n());
                    AttributeValue size = w.m().get("size");
                    sizes.put(n, size == null || size.n() == null ? 0 : Integer.parseInt(size.n()));
                }
            }
        }
        Map<String, String> from = new HashMap<>();
        AttributeValue targets = item.get("targets");
        if (targets != null && targets.hasL()) {
            for (AttributeValue t : targets.l()) {
                if (t.hasM()) {
                    String id = s(t.m(), "targetId");
                    String fv = s(t.m(), "fromVersion");
                    if (id != null && fv != null) {
                        from.put(id, fv);
                    }
                }
            }
        }
        AttributeValue fv = item.get("fromVersions");
        if (fv != null && fv.hasM()) {
            fv.m().forEach((k, v) -> {
                if (v.s() != null) {
                    from.put(k, v.s());
                }
            });
        }
        long freshness = defaultSignalFreshnessMs;
        boolean window = false;
        AttributeValue rules = item.get("rules");
        if (rules != null && rules.hasM()) {
            AttributeValue f = rules.m().get("signalFreshnessMs");
            if (f != null && f.n() != null) {
                try {
                    freshness = intIn(f, RULE_INTS.get("signalFreshnessMs"));
                } catch (IllegalArgumentException invalid) {
                    // content() refuses the same value, so this row admits nothing; keep the default here.
                }
            }
            window = rules.m().containsKey("installWindow");
        }
        double rate = 0;
        AttributeValue r = item.get("ratePerSecond");
        if (r != null && r.n() != null) {
            rate = Double.parseDouble(r.n());
        }
        AttributeValue late = item.get("includeLateJoiners");
        boolean includeLate = late != null && Boolean.TRUE.equals(late.bool());
        return new CampaignRow(cid, content(item, cid), Collections.unmodifiableMap(from),
                Collections.unmodifiableMap(sizes), Collections.unmodifiableMap(new HashMap<>(waveVins)),
                includeLate, rate, freshness, window, s(item, "status"));
    }

    private static OtaOfferBuilder.CampaignContent content(Map<String, AttributeValue> item, String cid) {
        String host = s(item, "manifestUrlHost");
        String sha = s(item, "manifestSha256");
        try {
            byte[] digest = sha == null ? null : hex(sha);
            return new OtaOfferBuilder.CampaignContent(cid, s(item, "bundleId"), s(item, "bundleVersion"), host,
                    s(item, "manifestKey"), digest, installRules(item.get("rules")));
        } catch (IllegalArgumentException incomplete) {
            return null;
        }
    }

    /** Boolean install rules the OTA API accepts ({@code services/ota/transitions.py} {@code _RULE_BOOLS}). */
    private static final List<String> RULE_BOOLS = java.util.Arrays.asList("requireParked", "requireIgnitionOff");
    /** Integer install rules and their inclusive ranges ({@code transitions.py} {@code _RULE_INTS}). */
    private static final Map<String, long[]> RULE_INTS;
    static {
        Map<String, long[]> m = new HashMap<>();
        m.put("maxSpeedKph", new long[] {0, 250});
        m.put("minSocPct", new long[] {0, 100});
        m.put("signalFreshnessMs", new long[] {1000, 3_600_000});
        RULE_INTS = Collections.unmodifiableMap(m);
    }
    private static final long[] MINUTE_RANGE = {0, 1439};

    /**
     * Maps a campaign row's {@code rules} map to the offer's {@code InstallRules} (security cycle 1 flink-sync W2):
     * the two-person-approved rules reach the car. Same keys, types and ranges as the OTA API's
     * {@code check_rules}. An absent {@code rules} or {@code {}} returns null (the car's defaults); a present key
     * that is absent stays unset (that rule's car default). {@code signalFreshnessMs} is cloud-only and not sent.
     *
     * @throws IllegalArgumentException for a non-map {@code rules}, an unknown key, a wrong type or an out-of-range
     *     value, so {@link #content} returns null and the row admits nothing
     */
    static com.meridian.ota.v1.InstallRules installRules(AttributeValue rules) {
        if (rules == null) {
            return null;
        }
        if (!rules.hasM()) {
            throw new IllegalArgumentException("rules is not a map");
        }
        if (rules.m().isEmpty()) {
            return null;
        }
        com.meridian.ota.v1.InstallRules.Builder b = com.meridian.ota.v1.InstallRules.newBuilder();
        for (Map.Entry<String, AttributeValue> e : rules.m().entrySet()) {
            String key = e.getKey();
            AttributeValue v = e.getValue();
            switch (key) {
                case "requireParked":
                    b.setRequireParked(bool(v));
                    break;
                case "requireIgnitionOff":
                    b.setRequireIgnitionOff(bool(v));
                    break;
                case "maxSpeedKph":
                    b.setMaxSpeedKph((int) intIn(v, RULE_INTS.get(key)));
                    break;
                case "minSocPct":
                    b.setMinSocPct((int) intIn(v, RULE_INTS.get(key)));
                    break;
                case "signalFreshnessMs":
                    intIn(v, RULE_INTS.get(key)); // validated; cloud-only (D8 admission), not sent to the car
                    break;
                case "installWindow": {
                    if (v == null || !v.hasM() || !v.m().keySet().equals(
                            new java.util.HashSet<>(java.util.Arrays.asList("startMinute", "endMinute")))) {
                        throw new IllegalArgumentException("installWindow must hold exactly startMinute, endMinute");
                    }
                    long start = intIn(v.m().get("startMinute"), MINUTE_RANGE);
                    long end = intIn(v.m().get("endMinute"), MINUTE_RANGE);
                    if (start == end) {
                        throw new IllegalArgumentException("installWindow start equals end");
                    }
                    b.setWindowStartMinute((int) start).setWindowEndMinute((int) end);
                    break;
                }
                default:
                    throw new IllegalArgumentException("unknown install rule " + key);
            }
        }
        return b.build();
    }

    private static boolean bool(AttributeValue v) {
        if (v == null || v.bool() == null) {
            throw new IllegalArgumentException("install rule is not a BOOL");
        }
        return v.bool();
    }

    /** A DynamoDB N holding an integer (an integral decimal counts, as the API's check does) within {@code range}. */
    private static long intIn(AttributeValue v, long[] range) {
        if (v == null || v.n() == null) {
            throw new IllegalArgumentException("install rule is not a number");
        }
        long n;
        try {
            n = new java.math.BigDecimal(v.n()).longValueExact();
        } catch (NumberFormatException | ArithmeticException notInt) {
            throw new IllegalArgumentException("install rule is not an integer", notInt);
        }
        if (n < range[0] || n > range[1]) {
            throw new IllegalArgumentException("install rule out of range");
        }
        return n;
    }

    private static String s(Map<String, AttributeValue> m, String k) {
        AttributeValue v = m.get(k);
        return v == null ? null : v.s();
    }

    /** Parses an S3 assignment object (a JSON array of VINs, as the OTA API writes it). */
    public static List<String> parseAssignment(byte[] json) throws java.io.IOException {
        return parseAssignment(json, UNCOUNTED);
    }

    /**
     * As {@link #parseAssignment(byte[])}; a VIN failing {@link #validVin} is dropped and counted as
     * {@link OtaSyncMetrics#CONTROL_VIN_DROPPED} in {@code metrics}.
     */
    public static List<String> parseAssignment(byte[] json, OtaMetrics metrics) throws java.io.IOException {
        JsonNode n = MAPPER.readTree(json);
        if (!n.isArray()) {
            throw new java.io.IOException("assignment is not a JSON array");
        }
        List<String> out = new ArrayList<>(n.size());
        for (JsonNode v : n) {
            String vin = v.asText();
            if (validVin(vin)) {
                out.add(vin);
            } else {
                metrics.inc(OtaSyncMetrics.CONTROL_VIN_DROPPED);
            }
        }
        return Collections.unmodifiableList(out);
    }

    // ---------------------------------------------------------------- broadcast

    /** Broadcast element: a control record, a refreshed RUNNING campaign, or a campaign that is no longer RUNNING. */
    @org.apache.flink.api.common.typeinfo.TypeInfo(OtaTypes.Factory.class)
    public static final class Broadcast implements Serializable {
        private static final long serialVersionUID = 1L;
        public final Control control;
        public final CampaignRow campaign;
        /** Set for a campaign that left RUNNING; its row is removed from broadcast state. */
        public final String removedCampaignId;
        /**
         * True for a control record the campaign refresh derived from an {@code ota-campaigns} row (prompt 421
         * backstop), false for a record read from {@code ota-control}. A backstop record replaces a stored record
         * for its key only when strictly newer ({@link OtaSyncVinFunction#applyBroadcast}).
         */
        public final boolean backstop;

        Broadcast(Control control, CampaignRow campaign, String removedCampaignId) {
            this(control, campaign, removedCampaignId, false);
        }

        Broadcast(Control control, CampaignRow campaign, String removedCampaignId, boolean backstop) {
            this.control = control;
            this.campaign = campaign;
            this.removedCampaignId = removedCampaignId;
            this.backstop = backstop;
        }

        public static Broadcast of(Control c) {
            return new Broadcast(c, null, null);
        }

        /** A control record derived from an {@code ota-campaigns} row by the refresh (prompt 421 backstop). */
        public static Broadcast backstop(Control c) {
            return new Broadcast(java.util.Objects.requireNonNull(c, "control"), null, null, true);
        }

        public static Broadcast of(CampaignRow r) {
            return new Broadcast(null, r, null);
        }

        public static Broadcast removed(String campaignId) {
            return new Broadcast(null, null, campaignId);
        }
    }

    // ---------------------------------------------------------------- candidate

    /**
     * VIN-stage output re-keyed by {@code (campaignId, wave)}: a candidate to admit, a checkin HOLD, or a checkin
     * CANCEL. A CANCEL travels as {@code hold = true} with the negated record time in {@link #holdIssuedAtMs}
     * ({@link #cancel}), so the record's codec (format version 1) is unchanged; a HOLD's time is always positive
     * ({@code parseControl} refuses {@code holdIssuedAtMs <= 0}).
     */
    @org.apache.flink.api.common.typeinfo.TypeInfo(OtaTypes.Factory.class)
    public static final class Candidate implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String vin;
        public final String campaignId;
        public final int wave;
        /** True for a checkin HOLD (D27 W1, D30) or CANCEL ({@link #isCancel}). */
        public final boolean hold;
        /**
         * The halt's {@code holdIssuedAtMs} for a HOLD; minus the cancel's {@code issuedAtMs} for a CANCEL; 0
         * otherwise.
         */
        public final long holdIssuedAtMs;

        public Candidate(String vin, String campaignId, int wave, boolean hold, long holdIssuedAtMs) {
            this.vin = vin;
            this.campaignId = campaignId;
            this.wave = wave;
            this.hold = hold;
            this.holdIssuedAtMs = holdIssuedAtMs;
        }

        /** A checkin CANCEL with the {@code CampaignCancelled} record's {@code issuedAtMs} (security cycle 1 W1). */
        public static Candidate cancel(String vin, String campaignId, int wave, long cancelIssuedAtMs) {
            if (cancelIssuedAtMs <= 0) {
                throw new IllegalArgumentException("cancelIssuedAtMs must be positive");
            }
            return new Candidate(vin, campaignId, wave, true, -cancelIssuedAtMs);
        }

        /** True for a checkin CANCEL built by {@link #cancel}. */
        public boolean isCancel() {
            return hold && holdIssuedAtMs < 0;
        }

        /** The cancel's {@code issuedAtMs} for a {@link #isCancel} candidate. */
        public long cancelIssuedAtMs() {
            if (!isCancel()) {
                throw new IllegalStateException("not a CANCEL");
            }
            return -holdIssuedAtMs;
        }

        public String waveKey() {
            return OtaSyncRecords.waveKey(campaignId, wave);
        }
    }

    private static byte[] hex(String s) {
        if (s.length() % 2 != 0) {
            throw new IllegalArgumentException("odd-length hex");
        }
        byte[] out = new byte[s.length() / 2];
        for (int i = 0; i < out.length; i++) {
            int hi = Character.digit(s.charAt(2 * i), 16);
            int lo = Character.digit(s.charAt(2 * i + 1), 16);
            if (hi < 0 || lo < 0) {
                throw new IllegalArgumentException("not hex");
            }
            out[i] = (byte) ((hi << 4) | lo);
        }
        return out;
    }
}
