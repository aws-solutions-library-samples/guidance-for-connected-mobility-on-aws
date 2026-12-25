// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.util.ArrayList;
import java.util.Base64;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

import org.apache.flink.configuration.Configuration;
import org.apache.flink.streaming.api.functions.source.RichSourceFunction;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import com.cms.telemetry.ota.OtaSyncRecords.Broadcast;
import com.cms.telemetry.ota.OtaSyncRecords.CampaignRow;
import com.cms.telemetry.ota.OtaSyncRecords.Control;
import com.google.protobuf.ByteString;
import com.google.protobuf.InvalidProtocolBufferException;
import com.meridian.ota.v1.SignedWaveAuthorization;
import com.meridian.ota.v1.WaveAuthorization;

import software.amazon.awssdk.core.ResponseBytes;
import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.ScanRequest;
import software.amazon.awssdk.services.s3.S3Client;
import software.amazon.awssdk.services.s3.model.GetObjectRequest;
import software.amazon.awssdk.services.s3.model.GetObjectResponse;
import software.amazon.awssdk.services.s3.model.NoSuchKeyException;

/**
 * Backstop for missed {@code ota-control} records (spec "Flink apps" item 1): every {@code refreshMs} (30 s) scans
 * {@code ota-campaigns} for RUNNING and HALTED rows (a HALTED row is kept so checkins of its halted
 * wave still get {@code HOLD}, D27 W1, D30; it never admits) and, in a second scan, CANCELLED rows (kept so the
 * cancelled campaign's assignment stays known and checkins of its cars get {@code CANCEL}, security cycle 1 W1; it
 * never admits), loads each wave's S3 assignment
 * ({@code ota/assignments/<campaignId>/wave-<n>.json}) and emits the rows; a campaign that left both is emitted as a
 * removal. With each row it emits the control records the row implies ({@link #derivedControls}: stored
 * authorizations of a RUNNING row, open halts, a CANCELLED row's cancel) as backstop records, so a stateless start
 * or a lost {@code ota-control} record is rebuilt within one refresh (prompt 421). Run at parallelism 1; the output
 * is broadcast.
 */
public class OtaSyncCampaignSource extends RichSourceFunction<Broadcast> {

    private static final long serialVersionUID = 1L;
    private static final Logger LOG = LoggerFactory.getLogger(OtaSyncCampaignSource.class);

    private final String campaignsTable;
    private final String assignmentsBucket;
    private final String region;
    private final long refreshMs;
    private final long defaultSignalFreshnessMs;

    private transient volatile boolean running;
    private transient DynamoDbClient ddb;
    private transient S3Client s3;
    private transient OtaMetrics metrics;

    public OtaSyncCampaignSource(String campaignsTable, String assignmentsBucket, String region, long refreshMs,
            long defaultSignalFreshnessMs) {
        if (campaignsTable == null || campaignsTable.isEmpty()) {
            throw new IllegalArgumentException("ota.campaigns.table is empty");
        }
        if (refreshMs < 1) {
            throw new IllegalArgumentException("ota.campaigns.refresh.ms must be >= 1");
        }
        this.campaignsTable = campaignsTable;
        this.assignmentsBucket = assignmentsBucket == null ? "" : assignmentsBucket;
        this.region = region;
        this.refreshMs = refreshMs;
        this.defaultSignalFreshnessMs = defaultSignalFreshnessMs;
    }

    @Override
    public void open(Configuration parameters) throws Exception {
        super.open(parameters);
        if (assignmentsBucket.isEmpty()) {
            // Fail closed at start: without the assignment no car is in any cohort.
            throw new IllegalStateException("ota.assignments.bucket is empty");
        }
        ddb = DynamoDbClient.builder().region(Region.of(region)).build();
        s3 = S3Client.builder().region(Region.of(region)).build();
        metrics = new OtaSyncMetrics.Flink(getRuntimeContext().getMetricGroup());
    }

    @Override
    public void run(SourceContext<Broadcast> ctx) throws Exception {
        running = true;
        Set<String> previous = new HashSet<>();
        while (running) {
            Set<String> seen = new HashSet<>();
            try {
                for (ScanRequest scan : scanRequests(campaignsTable)) {
                    for (Map<String, AttributeValue> item : ddb.scanPaginator(scan).items()) {
                        CampaignRow row = load(item);
                        seen.add(row.campaignId);
                        List<Broadcast> elements = elementsFor(row, item, metrics);
                        synchronized (ctx.getCheckpointLock()) {
                            for (Broadcast b : elements) {
                                ctx.collect(b);
                            }
                        }
                    }
                }
                for (String gone : previous) {
                    if (!seen.contains(gone)) {
                        synchronized (ctx.getCheckpointLock()) {
                            ctx.collect(Broadcast.removed(gone));
                        }
                    }
                }
                previous = seen;
            } catch (RuntimeException e) {
                // Keep the last rows on a failed refresh; control records still flow.
                LOG.warn("OTA campaign refresh failed: {}", e.getMessage());
            }
            Thread.sleep(refreshMs);
        }
    }

    /** RUNNING and HALTED rows (D30: a halted campaign must stay visible to the VIN stage for checkin HOLDs). */
    static final String SCAN_FILTER = "#s IN (:running, :halted)";

    /** The refresh scan: RUNNING and HALTED rows of {@code table}. */
    static ScanRequest scanRequest(String table) {
        return ScanRequest.builder()
                .tableName(table)
                .consistentRead(true) // security p421 c1 S4: a stale RUNNING item must not reopen a halted wave
                .filterExpression(SCAN_FILTER)
                .expressionAttributeNames(Map.of("#s", "status"))
                .expressionAttributeValues(Map.of(
                        ":running", AttributeValue.builder().s(OtaSyncRecords.STATUS_RUNNING).build(),
                        ":halted", AttributeValue.builder().s(OtaSyncRecords.STATUS_HALTED).build()))
                .build();
    }

    /** CANCELLED rows (security cycle 1 W1: a cancelled campaign's assignment must stay known for checkin CANCELs). */
    static final String CANCELLED_SCAN_FILTER = "#s = :cancelled";

    /** CMS {@code ota-campaigns} status of a cancelled campaign (services/ota). */
    static final String STATUS_CANCELLED = "CANCELLED";

    /** The refresh scan of CANCELLED rows of {@code table}. */
    static ScanRequest cancelledScanRequest(String table) {
        return ScanRequest.builder()
                .tableName(table)
                .consistentRead(true)
                .filterExpression(CANCELLED_SCAN_FILTER)
                .expressionAttributeNames(Map.of("#s", "status"))
                .expressionAttributeValues(Map.of(
                        ":cancelled", AttributeValue.builder().s(STATUS_CANCELLED).build()))
                .build();
    }

    /** Every scan of one refresh pass: RUNNING and HALTED rows, then CANCELLED rows. */
    static List<ScanRequest> scanRequests(String table) {
        return List.of(scanRequest(table), cancelledScanRequest(table));
    }

    private CampaignRow load(Map<String, AttributeValue> item) throws java.io.IOException {
        return loadRow(item, s3, assignmentsBucket, defaultSignalFreshnessMs, metrics);
    }

    /** What one refreshed item emits: its row, then the backstop records it implies (prompt 421). */
    static List<Broadcast> elementsFor(CampaignRow row, Map<String, AttributeValue> item, OtaMetrics metrics) {
        List<Broadcast> out = new ArrayList<>();
        out.add(Broadcast.of(row));
        for (Control c : derivedControls(item, metrics, System.currentTimeMillis())) {
            out.add(Broadcast.backstop(c));
        }
        return out;
    }

    /**
     * The control records an {@code ota-campaigns} item implies (prompt 421 backstop), so a stateless start or a
     * lost {@code ota-control} record cannot leave a running campaign stalled or a halt or cancel unknown:
     * <ul>
     *   <li>Item with {@code cancellation.issuedAtMs} (written by the OTA API role only): one
     *       {@code CampaignCancelled}, whatever {@code status} says, and no {@code WaveOpened} (security p421 c1 S1:
     *       {@code status} is also writable by the status role). A CANCELLED item without it is refused.</li>
     *   <li>RUNNING item without {@code cancellation}: one {@code WaveOpened} per {@code authorizations[<wave>]}, carrying the stored signed bytes
     *       ({@code SignedWaveAuthorization} of {@code authorizationBytes} and {@code signatureDer}, as
     *       {@code services/ota/signing.py} publishes it) and the authorization's own {@code issuedAtMs}. Any other
     *       status, or any item carrying a {@code cancellation} map (even a malformed one), yields none, so the
     *       backstop never opens a halted or cancelled campaign's wave.</li>
     *   <li>Any item: one {@code WaveHalted} per open {@code haltHistory} entry (no {@code clearedAtMs}) with its
     *       {@code decidedAtMs} and {@code holdIssuedAtMs}; it lists no {@code holdVins} (checkin HOLDs cover the
     *       wave's cars).</li>
     * </ul>
     * A hold or decision time more than {@link #MAX_FUTURE_SKEW_MS} ahead of {@code nowMs} is refused (security p421
     * c1 S2): such a halt would outrank every later resume for the life of the job's state.
     * A field that does not parse, or an authorization naming another campaign or wave, is skipped and counted as
     * {@link OtaSyncMetrics#BACKSTOP_FIELD_REFUSED}; the topic record, if any, still applies.
     */
    static List<Control> derivedControls(Map<String, AttributeValue> item, OtaMetrics metrics) {
        return derivedControls(item, metrics, System.currentTimeMillis());
    }

    /** The car's clamp on a HOLD/CANCEL ahead of its clock (SDV {@code bounds.hpp} {@code kMaxFutureSkewMs}). */
    static final long MAX_FUTURE_SKEW_MS = 5L * 60 * 1000;

    /** As {@link #derivedControls(Map, OtaMetrics)} at processing time {@code nowMs}. */
    static List<Control> derivedControls(Map<String, AttributeValue> item, OtaMetrics metrics, long nowMs) {
        List<Control> out = new ArrayList<>();
        AttributeValue idAttr = item.get("campaignId");
        String cid = idAttr == null ? null : idAttr.s();
        if (cid == null || cid.isEmpty()) {
            return out;
        }
        AttributeValue statusAttr = item.get("status");
        String status = statusAttr == null || statusAttr.s() == null ? "" : statusAttr.s();
        AttributeValue cancellation = item.get("cancellation");
        boolean hasCancellation = cancellation != null && cancellation.hasM();
        if (hasCancellation || STATUS_CANCELLED.equals(status)) {
            long issued = hasCancellation ? positive(cancellation.m().get("issuedAtMs")) : 0L;
            if (issued > 0 && issued <= nowMs + MAX_FUTURE_SKEW_MS) {
                out.add(new Control(Control.CAMPAIGN_CANCELLED, cid, -1, issued, 0L, 0L, null));
            } else {
                metrics.inc(OtaSyncMetrics.BACKSTOP_FIELD_REFUSED);
            }
        } else if (OtaSyncRecords.STATUS_RUNNING.equals(status)) {
            AttributeValue auths = item.get("authorizations");
            if (auths != null && auths.hasM()) {
                for (Map.Entry<String, AttributeValue> e : auths.m().entrySet()) {
                    Control open = opened(cid, e.getKey(), e.getValue());
                    if (open == null) {
                        metrics.inc(OtaSyncMetrics.BACKSTOP_FIELD_REFUSED);
                    } else {
                        out.add(open);
                    }
                }
            }
        }
        AttributeValue history = item.get("haltHistory");
        if (history != null && history.hasL()) {
            long newestAuth = newestAuthorizationIssuedAt(item.get("authorizations"));
            for (AttributeValue h : history.l()) {
                if (!h.hasM() || isSet(h.m().get("clearedAtMs"))) {
                    continue;
                }
                Control halt = halted(cid, h.m(), newestAuth);
                if (halt != null && (halt.holdIssuedAtMs > nowMs + MAX_FUTURE_SKEW_MS
                        || halt.decidedAtMs > nowMs + MAX_FUTURE_SKEW_MS)) {
                    halt = null;
                }
                if (halt == null) {
                    metrics.inc(OtaSyncMetrics.BACKSTOP_FIELD_REFUSED);
                } else {
                    out.add(halt);
                }
            }
        }
        return out;
    }

    private static Control opened(String cid, String waveKey, AttributeValue stored) {
        try {
            int wave = Integer.parseInt(waveKey);
            if (wave < 0 || stored == null || !stored.hasM()) {
                return null;
            }
            AttributeValue bytes = stored.m().get("authorizationBytes");
            AttributeValue sig = stored.m().get("signatureDer");
            if (bytes == null || bytes.b() == null || sig == null || sig.b() == null) {
                return null;
            }
            WaveAuthorization auth = WaveAuthorization.parseFrom(bytes.b().asByteArray());
            if (!cid.equals(auth.getCampaignId()) || auth.getWave() != wave || auth.getIssuedAtMs() <= 0) {
                return null;
            }
            String signed = Base64.getEncoder().encodeToString(SignedWaveAuthorization.newBuilder()
                    .setAuthorizationBytes(ByteString.copyFrom(bytes.b().asByteArray()))
                    .setSignatureDer(ByteString.copyFrom(sig.b().asByteArray()))
                    .build().toByteArray());
            return new Control(Control.WAVE_OPENED, cid, wave, auth.getIssuedAtMs(), 0L, 0L, signed);
        } catch (NumberFormatException | InvalidProtocolBufferException e) {
            return null;
        }
    }

    /**
     * The {@code WaveHalted} an open {@code haltHistory} entry implies. An operator halt stores its
     * {@code holdIssuedAtMs} ({@code services/ota/transitions.py}); a SYSTEM halt written by the status app stores
     * only {@code decidedAtMs} and publishes its hold time on {@code ota-control} alone
     * ({@code OtaStatusProcessor.CampaignTableWriter.writeHalt}). For such an entry the hold time is
     * {@code max(decidedAtMs, newestAuthorizationIssuedAtMs + 1)}: strictly after every authorization stored for the
     * campaign (none can be stored once the wave is halted, signing.py), so no stored {@code WaveOpened} supersedes
     * it, and normally earlier than the status app's own hold time (its clock read after the halt commit), so the
     * topic record (newer) replaces it when it arrives; under clock skew the derived time may be the later one, and
     * the stored halt then stays the derived one, still a HOLD (review p421 c1 Critical). A resume clears the entry
     * and signs an authorization at its own, later time, which reopens the wave.
     */
    private static Control halted(String cid, Map<String, AttributeValue> entry, long newestAuthorizationIssuedAtMs) {
        long wave = nonNegative(entry.get("wave"));
        long decided = positive(entry.get("decidedAtMs"));
        long hold = positive(entry.get("holdIssuedAtMs"));
        if (wave < 0 || wave > Integer.MAX_VALUE || decided <= 0) {
            return null;
        }
        if (hold <= 0) {
            hold = Math.max(decided, newestAuthorizationIssuedAtMs + 1);
        }
        return new Control(Control.WAVE_HALTED, cid, (int) wave, 0L, decided, hold, null);
    }

    /**
     * The newest {@code issued_at_ms} over the item's stored authorizations ({@code transitions._newest_issued_at});
     * 0 when none parses. An authorization that does not parse is skipped here (it is counted where it is derived).
     */
    static long newestAuthorizationIssuedAt(AttributeValue auths) {
        long newest = 0L;
        if (auths == null || !auths.hasM()) {
            return newest;
        }
        for (AttributeValue stored : auths.m().values()) {
            AttributeValue bytes = stored != null && stored.hasM() ? stored.m().get("authorizationBytes") : null;
            if (bytes == null || bytes.b() == null) {
                continue;
            }
            try {
                newest = Math.max(newest, WaveAuthorization.parseFrom(bytes.b().asByteArray()).getIssuedAtMs());
            } catch (InvalidProtocolBufferException e) {
                // skipped
            }
        }
        return newest;
    }

    /** True for a present, non-NULL attribute. */
    private static boolean isSet(AttributeValue v) {
        return v != null && !Boolean.TRUE.equals(v.nul());
    }

    /** The number attribute as a long when positive, else 0. */
    private static long positive(AttributeValue v) {
        long n = nonNegative(v);
        return n > 0 ? n : 0L;
    }

    /** The number attribute as a long when it is a non-negative integer, else -1. */
    private static long nonNegative(AttributeValue v) {
        if (v == null || v.n() == null) {
            return -1L;
        }
        try {
            long n = Long.parseLong(v.n());
            return n >= 0 ? n : -1L;
        } catch (NumberFormatException e) {
            return -1L;
        }
    }

    /**
     * Builds the {@link CampaignRow} for an {@code ota-campaigns} item, loading each wave's S3 assignment (shared with
     * {@link OtaSyncCohortReload}).
     */
    static CampaignRow loadRow(Map<String, AttributeValue> item, S3Client s3, String bucket,
            long defaultSignalFreshnessMs, OtaMetrics metrics) throws java.io.IOException {
        String cid = item.get("campaignId").s();
        Map<Integer, List<String>> waveVins = new HashMap<>();
        AttributeValue waves = item.get("waves");
        if (waves != null && waves.hasL()) {
            for (AttributeValue w : waves.l()) {
                if (w.hasM() && w.m().containsKey("wave")) {
                    int n = Integer.parseInt(w.m().get("wave").n());
                    waveVins.put(n, assignment(s3, bucket, cid, n, metrics));
                }
            }
        }
        return OtaSyncRecords.campaignFromItem(item, waveVins, defaultSignalFreshnessMs);
    }

    private static List<String> assignment(S3Client s3, String bucket, String campaignId, int wave,
            OtaMetrics metrics) throws java.io.IOException {
        try {
            ResponseBytes<GetObjectResponse> obj = s3.getObjectAsBytes(GetObjectRequest.builder()
                    .bucket(bucket)
                    .key("ota/assignments/" + campaignId + "/wave-" + wave + ".json")
                    .build());
            return OtaSyncRecords.parseAssignment(obj.asByteArray(), metrics);
        } catch (NoSuchKeyException none) {
            return List.of();
        }
    }

    @Override
    public void cancel() {
        running = false;
    }

    @Override
    public void close() throws Exception {
        if (ddb != null) {
            ddb.close();
        }
        if (s3 != null) {
            s3.close();
        }
        super.close();
    }
}
