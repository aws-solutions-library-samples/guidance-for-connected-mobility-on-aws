// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.CANSignal;
import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.DecoderManifest;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.Assume;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.io.File;
import java.nio.file.Files;
import java.util.*;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

/**
 * Opt-in live-row checks (spec 2026-12-02-fwe-campaign-expressiveness, T5.2b):
 * <ol>
 *   <li>Validation — no RUNNING row or template is refused by the 4-arg validator.</li>
 *   <li>Sync-ID drift — for every RUNNING row that validates and whose stored {@code syncId}
 *       attribute differs from what {@link SyncIds#schemeSyncId} would compute today, fail and
 *       report the delta (a changed ID re-sends the scheme and clears every on-car buffer).
 *       Requires the manifest sync-ID as the first non-numeric token in
 *       {@code LIVE_MANIFEST_IDS_FILE} (e.g. {@code cms-fleet-v3@d709385d19c5}); drift check is
 *       skipped if that token is absent.</li>
 *   <li>Per-car bytes — the largest sum of serialised scheme sizes across any single car is
 *       printed (report only, no failure).</li>
 * </ol>
 *
 * <pre>
 * # Scan the campaigns table
 * aws dynamodb scan --table-name cms-staging-campaigns --region us-west-2 --output json \
 *   > /tmp/rows.json
 *
 * # ids.txt — optional first line: manifest syncId (non-numeric, e.g. cms-fleet-v3@d709385d19c5)
 * #           remaining tokens: signal IDs (integers)
 * # string-ids.txt — space-separated integer signal IDs for string-typed signals (optional)
 * # features.json — {"features":{"custom_function_examples":false,"named_signal_interface":false,
 * #                               "store_and_forward":false},
 * #                  "store_and_forward":{"max_partition_bytes":104857600,"max_car_bytes":524288000,
 * #                                       "max_time_to_live_seconds":2592000}}
 *
 * LIVE_ROWS_FILE=/tmp/rows.json \
 * LIVE_MANIFEST_IDS_FILE=/tmp/ids.txt \
 * LIVE_STRING_IDS_FILE=/tmp/string-ids.txt \
 * LIVE_FEATURES_FILE=/tmp/features.json \
 *   mvn -o -q test -Dtest=CampaignSchemeValidatorLiveRowsTest
 * </pre>
 *
 * Skipped when {@code LIVE_ROWS_FILE} or {@code LIVE_MANIFEST_IDS_FILE} is unset (never runs in CI).
 */
public class CampaignSchemeValidatorLiveRowsTest {

    // ── DDB-JSON helpers ─────────────────────────────────────────────────────

    private static AttributeValue toAv(JsonNode n) {
        if (n.has("S")) return AttributeValue.fromS(n.get("S").asText());
        if (n.has("N")) return AttributeValue.fromN(n.get("N").asText());
        if (n.has("BOOL")) return AttributeValue.fromBool(n.get("BOOL").asBoolean());
        if (n.has("NULL")) return AttributeValue.fromNul(true);
        if (n.has("L")) {
            List<AttributeValue> l = new ArrayList<>();
            for (JsonNode x : n.get("L")) l.add(toAv(x));
            return AttributeValue.fromL(l);
        }
        if (n.has("M")) return AttributeValue.fromM(toMap(n.get("M")));
        if (n.has("SS")) {
            List<String> ss = new ArrayList<>();
            for (JsonNode x : n.get("SS")) ss.add(x.asText());
            return AttributeValue.fromSs(ss);
        }
        if (n.has("NS")) {
            List<String> ns = new ArrayList<>();
            for (JsonNode x : n.get("NS")) ns.add(x.asText());
            return AttributeValue.fromNs(ns);
        }
        throw new IllegalArgumentException("unsupported DynamoDB JSON node: " + n);
    }

    private static Map<String, AttributeValue> toMap(JsonNode m) {
        Map<String, AttributeValue> out = new HashMap<>();
        m.fields().forEachRemaining(e -> out.put(e.getKey(), toAv(e.getValue())));
        return out;
    }

    // ── Env-file parsing helpers ──────────────────────────────────────────────

    /**
     * Parses a manifest IDs file. The file is whitespace-separated tokens; the first non-numeric
     * token (if any) is treated as the manifest sync-ID (e.g. {@code cms-fleet-v3@abc12}).
     * Numeric tokens are added to {@code out}.
     *
     * @return the manifest sync-ID, or {@code null} if none was found
     */
    static String parseManifestIdsFile(String path, Set<Integer> out) throws Exception {
        String syncId = null;
        for (String tok : new String(Files.readAllBytes(new File(path).toPath())).trim().split("\\s+")) {
            if (tok.isEmpty()) continue;
            try {
                out.add(Integer.parseInt(tok));
            } catch (NumberFormatException e) {
                if (syncId == null) syncId = tok; // first non-numeric = manifest syncId
            }
        }
        return syncId;
    }

    /** Parses a space-separated integer file. Returns an empty set if {@code path} is null. */
    static Set<Integer> parseStringIdsFile(String path) throws Exception {
        Set<Integer> out = new HashSet<>();
        if (path == null) return out;
        for (String tok : new String(Files.readAllBytes(new File(path).toPath())).trim().split("\\s+")) {
            if (tok.isEmpty()) continue;
            out.add(Integer.parseInt(tok));
        }
        return out;
    }

    /**
     * Parses an agent-features JSON file. Returns {@link AgentFeatures#ALL_OFF} if {@code path}
     * is null. Schema: {@code {"features":{"custom_function_examples":bool,
     * "named_signal_interface":bool,"store_and_forward":bool},
     * "store_and_forward":{"max_partition_bytes":n,"max_car_bytes":n,"max_time_to_live_seconds":n}}}.
     * A missing byte cap takes the spec D12 default; a missing TTL cap is 0, which refuses every partition TTL, as
     * {@link AgentFeatures#fromParams} does in the deployed processor (review g8t cycle 1 W1).
     */
    static AgentFeatures parseFeaturesFile(String path) throws Exception {
        if (path == null) return AgentFeatures.ALL_OFF;
        JsonNode root = new ObjectMapper().readTree(new File(path));
        JsonNode f = root.get("features");
        boolean cfn = f != null && f.has("custom_function_examples")
                && f.get("custom_function_examples").asBoolean();
        boolean nsi = f != null && f.has("named_signal_interface")
                && f.get("named_signal_interface").asBoolean();
        boolean snf = f != null && f.has("store_and_forward")
                && f.get("store_and_forward").asBoolean();
        JsonNode snfNode = root.get("store_and_forward");
        long maxPart = snfNode != null && snfNode.has("max_partition_bytes")
                ? snfNode.get("max_partition_bytes").asLong() : 104_857_600L;
        long maxCar  = snfNode != null && snfNode.has("max_car_bytes")
                ? snfNode.get("max_car_bytes").asLong()  : 524_288_000L;
        long maxTtl  = snfNode != null && snfNode.has("max_time_to_live_seconds")
                ? snfNode.get("max_time_to_live_seconds").asLong() : 0L;
        return new AgentFeatures(cfn, nsi, snf, maxPart, maxCar, maxTtl);
    }

    // ── ManifestInfo / sink builders ──────────────────────────────────────────

    /**
     * Builds a {@link CampaignSyncProcessor.ManifestInfo} from a sync-ID and signal-ID sets.
     * Uses minimal proto bytes; {@code planForCar} only reads the ID and signal-ID sets.
     */
    static CampaignSyncProcessor.ManifestInfo makeManifestInfo(
            String syncId, Set<Integer> signalIds, Set<Integer> stringSignalIds) {
        DecoderManifest.Builder dm = DecoderManifest.newBuilder().setSyncId(syncId);
        for (int id : signalIds) {
            dm.addCanSignals(CANSignal.newBuilder().setSignalId(id).build());
        }
        byte[] bytes = dm.build().toByteArray();
        String baseName = SyncIds.baseName(syncId);
        return new CampaignSyncProcessor.ManifestInfo(bytes, syncId, baseName,
                Collections.unmodifiableSet(new HashSet<>(signalIds)),
                Collections.unmodifiableSet(new HashSet<>(stringSignalIds)));
    }

    /**
     * Creates a {@link CampaignSyncProcessor.CampaignSyncSink} wired with the given features.
     * No live AWS clients are initialised; the sink is usable only for {@code planForCar}.
     */
    static CampaignSyncProcessor.CampaignSyncSink makeSink(AgentFeatures features) {
        // The 6-arg constructor sets `this.features`; ensureClients() is never triggered here.
        return new CampaignSyncProcessor.CampaignSyncSink("", "", "", "", "", features);
    }

    // ── Package-private static logic helpers (tested by LogicTest) ───────────

    /**
     * Calls {@code planForCar} once per row (single-row plan — no deduplication) and returns
     * the flat list of outcomes.
     *
     * <p>Uses {@code features} when validating each row.  A mutant that always uses
     * {@link AgentFeatures#ALL_OFF} instead will refuse rows that require feature gates.
     */
    // MUTANT: features ignored (ALL_OFF always) — S&F rows get refused instead of accepted
    static List<CampaignSyncProcessor.CarSyncPlan.RowOutcome> buildSingleRowOutcomes(
            List<Map<String, AttributeValue>> rows,
            CampaignSyncProcessor.ManifestInfo manifest,
            AgentFeatures features) {
        CampaignSyncProcessor.CampaignSyncSink sink = makeSink(features);
        List<CampaignSyncProcessor.CarSyncPlan.RowOutcome> result = new ArrayList<>(rows.size());
        for (Map<String, AttributeValue> row : rows) {
            // VIN only affects deduplication; with one row it is irrelevant.
            CampaignSyncProcessor.CarSyncPlan plan =
                    sink.planForCar("_live_", Collections.singletonList(row), manifest);
            result.add(plan.outcomes.get(0));
        }
        return result;
    }

    /**
     * Lists the 2a content keys the row's {@code collectionScheme} uses ({@code dataPartitions},
     * {@code signalOptions}, {@code conditionExpression}), as a hint for where a drift comes from.
     * It names what the row has, not a proven cause (the stored scheme's content isn't available):
     * "row has: partitions, options"; "no 2a keys" when it has none of them.
     */
    static String driftReason(CampaignSyncProcessor.CarSyncPlan.RowOutcome out) {
        AttributeValue csAv = out.row.get("collectionScheme");
        Map<String, AttributeValue> cs = (csAv == null || csAv.m() == null) ? Map.of() : csAv.m();
        List<String> keys = new ArrayList<>();
        if (cs.containsKey("dataPartitions"))      keys.add("partitions");
        if (cs.containsKey("signalOptions"))       keys.add("options");
        if (cs.containsKey("conditionExpression")) keys.add("condition");
        return keys.isEmpty() ? "no 2a keys" : "row has: " + String.join(", ", keys);
    }

    /**
     * Asserts that the manifest sync-ID is non-null; throws {@link AssertionError} if it is.
     * A missing sync-ID means the drift check cannot run; the gate MUST NOT pass silently.
     *
     * <p>MUTANT: replace throw with a no-op (log and continue) →
     * {@code syncIdRequired_missingFails} catches it.
     */
    static void assertSyncIdPresent(String syncId) {
        if (syncId == null) {
            throw new AssertionError(
                "Manifest sync-ID not found in LIVE_MANIFEST_IDS_FILE."
                + " The file must start with a non-numeric sync-ID token"
                + " (e.g. cms-fleet-v3@d709385d19c5) for the drift check to run."
                + " Fix: re-run the Python preflight with --out-dir so it writes the sync ID"
                + " as the first token of manifest_ids.txt.");
        }
    }

    /**
     * Returns a drift report entry {@code "campaignId: storedId -> newId (reason)"} for each
     * outcome whose row's {@code syncId} attribute differs from {@code outcome.syncId}.
     *
     * <p>Outcomes with {@code notSentReason != null} (refused rows) are skipped.
     *
     * @return empty list when no drift is detected
     */
    // MUTANT: ID change not reported — if always returns empty, changed IDs are silently missed
    static List<String> detectSyncIdDrift(
            List<CampaignSyncProcessor.CarSyncPlan.RowOutcome> outcomes) {
        List<String> drifts = new ArrayList<>();
        for (CampaignSyncProcessor.CarSyncPlan.RowOutcome out : outcomes) {
            if (out.notSentReason != null) continue; // refused — no scheme to compare
            AttributeValue storedAv = out.row.get("syncId");
            if (storedAv == null || storedAv.s() == null) continue; // not yet written to DDB
            String stored = storedAv.s();
            if (!stored.equals(out.syncId)) {
                String cid = out.row.containsKey("campaignId") ? out.row.get("campaignId").s() : "?";
                drifts.add(cid + ": " + stored + " -> " + out.syncId
                        + " (" + driftReason(out) + ")");
            }
        }
        return drifts;
    }

    /**
     * Returns the total serialised scheme bytes that WOULD be sent to each car.
     *
     * <p>Outcomes targeting {@code "all"} are counted for EVERY VIN in {@code allVins}.
     * Outcomes targeting {@code "vehicle:<VIN>"} are counted only for that VIN.  Only outcomes
     * with {@code notSentReason == null} contribute.
     *
     * <p>When {@code allVins} is empty, the method uses the pseudo-VIN {@code "_all_"} so that
     * {@code all}-target rows are still reported.
     *
     * @param outcomes outcomes from {@link #buildSingleRowOutcomes}
     * @param allVins  VINs extracted from {@code vehicle:<VIN>} targetArn values
     * @return map VIN → total bytes; never null
     */
    // MUTANT: all rows not counted per car — if "all" target is excluded, byte totals under-count
    static Map<String, Long> schemeBytesPerVin(
            List<CampaignSyncProcessor.CarSyncPlan.RowOutcome> outcomes,
            Set<String> allVins) {
        Set<String> effectiveVins = allVins.isEmpty() ? Collections.singleton("_all_") : allVins;
        Map<String, Long> result = new LinkedHashMap<>();
        for (String vin : effectiveVins) {
            result.put(vin, 0L);
        }
        for (CampaignSyncProcessor.CarSyncPlan.RowOutcome out : outcomes) {
            if (out.notSentReason != null || out.scheme == null) continue;
            String target = out.row.containsKey("targetArn") ? out.row.get("targetArn").s() : "";
            int schemeBytes = out.scheme.getSerializedSize();
            boolean isAll = "all".equals(target);
            for (String vin : effectiveVins) {
                if (isAll || ("vehicle:" + vin).equals(target)) {
                    result.merge(vin, (long) schemeBytes, Long::sum);
                }
            }
        }
        return result;
    }

    // ── Test: validation ─────────────────────────────────────────────────────

    /**
     * Validates every RUNNING row and template using the 4-arg overload that includes string
     * signal IDs and feature-gate settings.  Fails if any would be refused.
     */
    @Test
    public void noRunningRowOrTemplateIsRefused() throws Exception {
        String rowsFile = System.getenv("LIVE_ROWS_FILE");
        String idsFile  = System.getenv("LIVE_MANIFEST_IDS_FILE");
        Assume.assumeTrue("LIVE_ROWS_FILE / LIVE_MANIFEST_IDS_FILE not set", rowsFile != null && idsFile != null);

        // ── Parse env files ───────────────────────────────────────────────────
        Set<Integer> manifest = new HashSet<>();
        parseManifestIdsFile(idsFile, manifest);                              // syncId not needed here
        Set<Integer> stringIds = parseStringIdsFile(System.getenv("LIVE_STRING_IDS_FILE"));
        AgentFeatures features = parseFeaturesFile(System.getenv("LIVE_FEATURES_FILE"));

        // ── Validate every row ────────────────────────────────────────────────
        JsonNode items = new ObjectMapper().readTree(new File(rowsFile)).get("Items");
        Map<String, Integer> summary = new TreeMap<>();
        List<String> refusedLive = new ArrayList<>();
        for (JsonNode item : items) {
            Map<String, AttributeValue> row = toMap(item);
            String status = row.containsKey("status") ? row.get("status").s() : "?";
            String target = row.containsKey("targetArn") ? row.get("targetArn").s().split(":")[0] : "?";
            CampaignSchemeValidator.ValidationResult r =
                    CampaignSchemeValidator.validate(row, manifest, stringIds, features);
            String nameErr = CampaignSchemeValidator.validateName(
                    row.containsKey("campaignName") ? row.get("campaignName").s() : "");
            List<String> codes = new ArrayList<>(new TreeSet<>(r.errorCodes));
            if (nameErr != null) codes.add(nameErr);
            String key = status + " " + target + " " + (codes.isEmpty() ? "ok" : "REFUSED " + codes)
                    + " undec=" + r.undecodableSignals.size() + " dup=" + r.duplicateSignals.size();
            summary.merge(key, 1, Integer::sum);
            if (!codes.isEmpty() && ("RUNNING".equals(status) || "template".equals(target))) {
                refusedLive.add(row.get("campaignId").s() + " " + codes);
            }
        }
        summary.forEach((k, v) -> System.out.println("LIVE-ROWS " + v + " " + k));
        assertEquals("RUNNING rows or templates the validator would refuse", Collections.emptyList(), refusedLive);
    }

    // ── Test: sync-ID drift + per-car bytes ───────────────────────────────────

    /**
     * For every RUNNING row that validates:
     * <ol>
     *   <li>Builds its scheme via the processor's builder ({@code buildSchemeForPlan}).</li>
     *   <li>Computes {@link SyncIds#schemeSyncId} and compares it against the stored
     *       {@code syncId} attribute; a mismatch means the scheme would be re-sent and all
     *       on-car buffers cleared.</li>
     *   <li>Prints the largest per-car scheme list in bytes (informational only).</li>
     * </ol>
     *
     * <p>The sync-ID drift check requires the manifest sync-ID to be supplied as the first
     * non-numeric token in {@code LIVE_MANIFEST_IDS_FILE}; it is skipped otherwise.
     */
    @Test
    public void noSyncIdDrift() throws Exception {
        String rowsFile = System.getenv("LIVE_ROWS_FILE");
        String idsFile  = System.getenv("LIVE_MANIFEST_IDS_FILE");
        Assume.assumeTrue("LIVE_ROWS_FILE / LIVE_MANIFEST_IDS_FILE not set", rowsFile != null && idsFile != null);

        // ── Parse env files ───────────────────────────────────────────────────
        Set<Integer> manifestSignalIds = new HashSet<>();
        String manifestSyncId = parseManifestIdsFile(idsFile, manifestSignalIds);
        Set<Integer> stringIds = parseStringIdsFile(System.getenv("LIVE_STRING_IDS_FILE"));
        AgentFeatures features = parseFeaturesFile(System.getenv("LIVE_FEATURES_FILE"));

        // If no manifest syncId was provided in the IDs file, fail: a gate that cannot check
        // must not pass.  Fix the LIVE_MANIFEST_IDS_FILE to start with the sync-ID token.
        assertSyncIdPresent(manifestSyncId);
        CampaignSyncProcessor.ManifestInfo manifest =
                makeManifestInfo(manifestSyncId, manifestSignalIds, stringIds);

        // ── Collect RUNNING rows and extract VINs ─────────────────────────────
        JsonNode items = new ObjectMapper().readTree(new File(rowsFile)).get("Items");
        List<Map<String, AttributeValue>> runningRows = new ArrayList<>();
        Set<String> allVins = new LinkedHashSet<>();
        for (JsonNode item : items) {
            Map<String, AttributeValue> row = toMap(item);
            String status = row.containsKey("status") ? row.get("status").s() : "?";
            if (!"RUNNING".equals(status)) continue;
            runningRows.add(row);
            String target = row.containsKey("targetArn") ? row.get("targetArn").s() : "";
            if (target.startsWith("vehicle:")) {
                allVins.add(target.substring("vehicle:".length()));
            }
        }

        // ── Build single-row outcomes ─────────────────────────────────────────
        List<CampaignSyncProcessor.CarSyncPlan.RowOutcome> outcomes =
                buildSingleRowOutcomes(runningRows, manifest, features);

        // ── Sync-ID drift check ───────────────────────────────────────────────
        List<String> drifts = detectSyncIdDrift(outcomes);
        drifts.forEach(d -> System.out.println("LIVE-ROWS DRIFT " + d));
        assertEquals(
                "RUNNING rows whose syncId would change (re-sends scheme, clears car buffers)",
                Collections.emptyList(), drifts);

        // ── Per-car byte report (informational only, no failure) ──────────────
        Map<String, Long> bytesPerVin = schemeBytesPerVin(outcomes, allVins);
        if (!bytesPerVin.isEmpty()) {
            Map.Entry<String, Long> largest = null;
            for (Map.Entry<String, Long> e : bytesPerVin.entrySet()) {
                if (largest == null || e.getValue() > largest.getValue()) largest = e;
            }
            if (largest != null) {
                System.out.println("LIVE-ROWS largest-car-scheme-bytes"
                        + " vin=" + largest.getKey()
                        + " bytes=" + largest.getValue()
                        + " (across " + allVins.size() + " VINs"
                        + ", " + runningRows.size() + " RUNNING rows)");
            }
        }
    }

    // ── Unit test: assertSyncIdPresent helper (no env vars needed) ───────────

    /**
     * Verifies that {@link #assertSyncIdPresent} throws when given {@code null} and passes
     * for a non-null value.  Runs without env vars; proves the drift-check gate fails closed.
     *
     * <p>MUTANT: "Java skips on a missing ID" — assertSyncIdPresent becomes a no-op;
     * this test expects AssertionError but gets none → {@code fail()} fires (caught).
     */
    @Test
    public void syncIdRequired_missingFails() {
        // null must throw
        // MUTANT: "Java skips on a missing ID" — assertSyncIdPresent becomes a no-op;
        // threw stays false → final assertTrue fires (caught).
        boolean threw = false;
        try {
            assertSyncIdPresent(null);
        } catch (AssertionError e) {
            threw = true;
            assertTrue("message should mention sync-ID or manifest",
                    e.getMessage().toLowerCase().contains("sync"));
        }
        assertTrue("assertSyncIdPresent(null) must throw AssertionError", threw);
        // non-null must not throw
        assertSyncIdPresent("cms-fleet-v3@abc123def456");
    }
}
