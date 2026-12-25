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
 *   <li>Sync-ID drift — every resolved car is planned the way the processor plans it on a check-in (its
 *       {@code all} and {@code vehicle:<vin>} RUNNING rows, {@code planForCar}, that car's own model manifest); a
 *       sent row whose sync ID differs from the one stored for that base fails (a changed ID re-sends the scheme
 *       and clears every on-car buffer), unless this code gives back the stored ID on an earlier build still in
 *       the decoder-manifest table (the car hasn't synced since its model moved; listed as pending). Needs
 *       {@code LIVE_CAR_MANIFESTS_FILE}; fails without it.</li>
 *   <li>Per-car bytes — the largest per-car scheme list is printed (report only).</li>
 * </ol>
 *
 * <p>Features: {@code LIVE_APP_PROPERTIES_FILE} (the deployed app's {@code describe-application} JSON) when set,
 * else {@code LIVE_FEATURES_FILE}; both are read through {@link AgentFeatures#fromParams}, as the processor reads
 * them. Prompt 242 added the per-car plan and the fromParams read: the harness had planned every car on one
 * manifest and read stage 4's feature flags as off, so it reported drift and UDS refusals the processor never had.
 *
 * <pre>
 * PF=$(mktemp -d)   # private out-dir (not a shared /tmp path); app.json holds account and role ARNs, keep it here
 * python3 deployment/scripts/fwe_sync_preflight.py --stage staging --region us-west-2 --out-dir $PF
 * aws kinesisanalyticsv2 describe-application --region us-west-2 \
 *   --application-name cms-staging-flink-campaign-sync-processor --output json &gt; $PF/app.json
 *
 * LIVE_ROWS_FILE=$PF/rows.json LIVE_MANIFEST_IDS_FILE=$PF/manifest_ids.txt \
 * LIVE_STRING_IDS_FILE=$PF/string_ids.txt LIVE_CAR_MANIFESTS_FILE=$PF/car_manifests.json \
 * LIVE_APP_PROPERTIES_FILE=$PF/app.json \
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
     * token (if any) is treated as the manifest sync-ID (e.g. {@code meridian-azimuth-v1@abc12}).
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
        // Prompt 242: turn the file into the processor's property names and read it with AgentFeatures.fromParams,
        // so every flag the deployed processor reads is read here too. The old hand-written parser knew 2a's three
        // flags only and read stage 4's uds_dtc_fetch as off, refusing every live UDS DTC row.
        Map<String, String> props = new HashMap<>();
        JsonNode f = root.get("features");
        if (f != null) {
            f.fields().forEachRemaining(e ->
                    props.put("fwe.feature." + e.getKey(), e.getValue().isBoolean() && e.getValue().asBoolean()
                            ? "true" : "false"));
        }
        JsonNode snfNode = root.get("store_and_forward");
        if (snfNode != null) {
            for (String k : new String[]{"max_partition_bytes", "max_car_bytes", "max_time_to_live_seconds"}) {
                if (snfNode.has(k)) props.put("fwe.snf." + k, snfNode.get(k).asText());
            }
        }
        return AgentFeatures.fromParams(org.apache.flink.api.java.utils.ParameterTool.fromMap(props));
    }

    /**
     * Reads the deployed processor's features from {@code aws kinesisanalyticsv2 describe-application --output json}:
     * the {@code consumer.config.0} property group, read by {@link AgentFeatures#fromParams} as {@code main()} does.
     * Fails if the group is absent (a gate must not fall back to defaults silently).
     */
    static AgentFeatures parseAppPropertiesFile(String path) throws Exception {
        JsonNode groups = new ObjectMapper().readTree(new File(path)).path("ApplicationDetail")
                .path("ApplicationConfigurationDescription").path("EnvironmentPropertyDescriptions")
                .path("PropertyGroupDescriptions");
        for (JsonNode g : groups) {
            if ("consumer.config.0".equals(g.path("PropertyGroupId").asText())) {
                Map<String, String> props = new HashMap<>();
                g.path("PropertyMap").fields().forEachRemaining(e -> props.put(e.getKey(), e.getValue().asText()));
                return AgentFeatures.fromParams(org.apache.flink.api.java.utils.ParameterTool.fromMap(props));
            }
        }
        throw new AssertionError("LIVE_APP_PROPERTIES_FILE " + path + " has no consumer.config.0 property group");
    }

    /** LIVE_APP_PROPERTIES_FILE (the deployed property map) when set, else LIVE_FEATURES_FILE, else all off. */
    static AgentFeatures resolveFeatures() throws Exception {
        String app = System.getenv("LIVE_APP_PROPERTIES_FILE");
        if (app != null) return parseAppPropertiesFile(app);
        return parseFeaturesFile(System.getenv("LIVE_FEATURES_FILE"));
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

    // ── Per-car drift check (prompt 242) ──────────────────────────────────────

    /**
     * {@code car_manifests.json} from {@code fwe_sync_preflight.py --out-dir}: each in-use base's manifest, and each
     * car's resolved sync ID ({@code null} = unresolved, which the processor skips).
     */
    static final class CarManifests {
        final Map<String, CampaignSyncProcessor.ManifestInfo> byBase;
        final Map<String, String> carSyncIds;
        /** Every build the decoder-manifest table still publishes (any base), by sync ID. */
        final Map<String, CampaignSyncProcessor.ManifestInfo> history;

        CarManifests(Map<String, CampaignSyncProcessor.ManifestInfo> byBase, Map<String, String> carSyncIds,
                     Map<String, CampaignSyncProcessor.ManifestInfo> history) {
            this.byBase = byBase;
            this.carSyncIds = carSyncIds;
            this.history = history;
        }
    }

    /** Fails closed when LIVE_CAR_MANIFESTS_FILE is unset: a drift gate that cannot plan each car must not pass. */
    static void assertCarManifestsPresent(String path) {
        if (path == null) {
            throw new AssertionError(
                "LIVE_CAR_MANIFESTS_FILE is not set. Each car syncs against its own model's manifest and the scheme"
                + " sync ID hashes that manifest's sync ID, so the drift check needs every car's manifest."
                + " Fix: re-run fwe_sync_preflight.py --out-dir and pass its car_manifests.json.");
        }
    }

    static CarManifests parseCarManifestsFile(String path) throws Exception {
        JsonNode root = new ObjectMapper().readTree(new File(path));
        Map<String, CampaignSyncProcessor.ManifestInfo> byBase = new TreeMap<>();
        root.path("manifests").fields().forEachRemaining(e -> {
            Set<Integer> ids = new HashSet<>();
            e.getValue().path("signal_ids").forEach(n -> ids.add(n.asInt()));
            Set<Integer> strs = new HashSet<>();
            e.getValue().path("string_ids").forEach(n -> strs.add(n.asInt()));
            String syncId = e.getValue().path("syncId").asText();
            if (!SyncIds.baseName(syncId).equals(e.getKey())) {
                throw new AssertionError("car_manifests.json: base " + e.getKey() + " names sync ID " + syncId);
            }
            byBase.put(e.getKey(), makeManifestInfo(syncId, ids, strs));
        });
        Map<String, String> cars = new TreeMap<>();
        root.path("cars").fields().forEachRemaining(e ->
                cars.put(e.getKey(), e.getValue().isNull() ? null : e.getValue().asText()));
        Map<String, CampaignSyncProcessor.ManifestInfo> history = new TreeMap<>();
        root.path("history").fields().forEachRemaining(e -> {
            Set<Integer> ids = new HashSet<>();
            e.getValue().path("signal_ids").forEach(n -> ids.add(n.asInt()));
            Set<Integer> strs = new HashSet<>();
            e.getValue().path("string_ids").forEach(n -> strs.add(n.asInt()));
            history.put(e.getKey(), makeManifestInfo(e.getKey(), ids, strs));
        });
        return new CarManifests(byBase, cars, history);
    }

    /**
     * The row's stored sync ID for {@code base}, read the way the processor's {@code storedRowSyncIdFor} reads it:
     * {@code syncIdByManifest.<base>.syncId} when present, else the top-level {@code syncId} for a
     * {@code vehicle:} row, else {@code null} (an {@code all} row not yet synced on that base).
     */
    // MUTANT P242-3: always the top-level syncId → an all row's per-base IDs are never compared
    static String storedSyncIdFor(Map<String, AttributeValue> row, String base) {
        AttributeValue sbm = row.get("syncIdByManifest");
        if (sbm != null && sbm.m() != null) {
            AttributeValue entry = sbm.m().get(base);
            if (entry != null && entry.m() != null) {
                AttributeValue sid = entry.m().get("syncId");
                if (sid != null && sid.s() != null) return sid.s();
            }
        }
        AttributeValue t = row.get("targetArn");
        if (t != null && t.s() != null && t.s().startsWith("vehicle:")) {
            AttributeValue sid = row.get("syncId");
            return sid == null ? null : sid.s();
        }
        return null;
    }

    /**
     * The earlier build (sync ID other than {@code currentSyncId}) on which {@code row} plans to {@code stored}, or
     * null. Plans the row alone, as the processor would on a car on that build.
     */
    // MUTANT P242-5: any changed ID treated as pending (always returns a build) → real drift passes
    static String earlierBuildThatGives(Map<String, AttributeValue> row, String stored, String currentSyncId,
                                        Map<String, CampaignSyncProcessor.ManifestInfo> history,
                                        CampaignSyncProcessor.CampaignSyncSink sink) {
        for (CampaignSyncProcessor.ManifestInfo h : history.values()) {
            if (h.syncId.equals(currentSyncId)) continue;
            CampaignSyncProcessor.CarSyncPlan p = sink.planForCar("_history_", Collections.singletonList(row), h);
            CampaignSyncProcessor.CarSyncPlan.RowOutcome o = p.outcomes.get(0);
            if (o.notSentReason == null && stored.equals(o.syncId)) return h.syncId;
        }
        return null;
    }

    /** The drift gate's pass conditions, separate so LogicTest can check each one fails. */
    static void assertGate(DriftReport rep) {
        assertTrue("no stored ID was compared: the drift check proved nothing", rep.compared > 0);
        assertEquals("input files disagree (re-run the preflight; use one out-dir per run)",
                Collections.emptyList(), new ArrayList<>(rep.inconsistent));
        assertEquals(
                "RUNNING rows whose syncId would change or that a car would lose (re-sends or drops the scheme)",
                Collections.emptyList(), new ArrayList<>(rep.drifts));
    }

    /** Result of {@link #perCarDrift}. */
    static final class DriftReport {
        final SortedSet<String> drifts = new TreeSet<>();
        /**
         * Rows whose stored ID differs from the current build's but is exactly what this code computes on an earlier
         * build still in the table: the car hasn't synced since its model moved, and gets the new ID on its next
         * check-in under any JAR. Listed, not failed; each one is also evidence that this code reproduces the
         * stored ID.
         */
        final SortedSet<String> pendingManifestMove = new TreeSet<>();
        /** Stored IDs this code reproduced: on the car's current build, or on the earlier build that wrote them. */
        int compared;
        /** Of {@link #compared}: stored IDs equal to the car's current-build ID. */
        int currentMatches;
        /** Reproduced stored IDs per base (current build or earlier). */
        final Map<String, Integer> comparedByBase = new TreeMap<>();
        /** Cars the processor also skips (no model manifest). Listed only. */
        final SortedSet<String> notPlanned = new TreeSet<>();
        /**
         * The input files disagree (a car's sync ID not in {@code manifests}, or a {@code vehicle:} row whose car is
         * not in {@code cars}). Fails the gate: a partial or mixed-run file must not pass with the cars it keeps.
         */
        final SortedSet<String> inconsistent = new TreeSet<>();
        final Map<String, Long> bytesPerVin = new TreeMap<>();
    }

    /**
     * Plans every resolved car the way the processor does on a check-in: its RUNNING rows targeting {@code all} or
     * {@code vehicle:<vin>}, through {@code planForCar} with that car's own manifest. A sent row whose computed sync
     * ID differs from its stored one for that base is a drift (the scheme would be re-sent and the car's buffers
     * cleared), unless this code gives back the stored ID on an earlier build in {@code history}
     * ({@code pendingManifestMove}: the car hasn't synced since its model moved, and any JAR re-sends it on its next
     * check-in). A row with a stored ID for the car's base that the plan now refuses is always a drift (the car would
     * lose the scheme); no earlier-build exception applies to refusals. Cars whose sync ID is null are listed in
     * {@code notPlanned}; a car whose sync ID names a build not in {@code manifests}, or a {@code vehicle:} row whose
     * car is not in {@code cars}, is {@code inconsistent}.
     */
    // MUTANT P242-2: one shared manifest for every car (the pre-242 harness) → per-model rows report drift
    static DriftReport perCarDrift(List<Map<String, AttributeValue>> runningRows, CarManifests cars,
                                   AgentFeatures features) {
        DriftReport rep = new DriftReport();
        CampaignSyncProcessor.CampaignSyncSink sink = makeSink(features);
        for (Map<String, AttributeValue> row : runningRows) {
            String target = row.containsKey("targetArn") ? row.get("targetArn").s() : "";
            if (target.startsWith("vehicle:") && !cars.carSyncIds.containsKey(target.substring(8))) {
                rep.inconsistent.add(row.get("campaignId").s() + ": car " + target.substring(8) + " not in cars");
            }
        }
        for (Map.Entry<String, String> car : cars.carSyncIds.entrySet()) {
            String vin = car.getKey();
            if (car.getValue() == null) {
                rep.notPlanned.add(vin + ": no manifest (the processor skips it)");
                continue;
            }
            CampaignSyncProcessor.ManifestInfo m = cars.byBase.get(SyncIds.baseName(car.getValue()));
            if (m == null || !m.syncId.equals(car.getValue())) {
                rep.inconsistent.add(vin + ": " + car.getValue() + " not in the file's manifests");
                continue;
            }
            List<Map<String, AttributeValue>> rows = new ArrayList<>();
            for (Map<String, AttributeValue> row : runningRows) {
                String target = row.containsKey("targetArn") ? row.get("targetArn").s() : "";
                if ("all".equals(target) || ("vehicle:" + vin).equals(target)) rows.add(row);
            }
            if (rows.isEmpty()) continue;
            CampaignSyncProcessor.CarSyncPlan plan = sink.planForCar(vin, rows, m);
            long bytes = 0;
            for (CampaignSyncProcessor.CarSyncPlan.RowOutcome out : plan.outcomes) {
                String stored = storedSyncIdFor(out.row, m.baseName);
                // MUTANT P242-8: refused rows skipped → a row the car was sent and now loses passes
                if (out.notSentReason != null) {
                    if (stored == null) continue;
                    String lost = out.row.get("campaignId").s() + " on " + m.baseName + ": " + stored
                            + " -> not sent (" + out.notSentReason + ")";
                    // Always drift, even when an earlier build gives back the stored ID: that shows nothing about
                    // what the old JAR does on this build, and the car loses the scheme either way (security c2 W).
                    // MUTANT P242-8b: pending when an earlier build reproduces it → a JAR-caused refusal passes
                    String wroteIt = earlierBuildThatGives(out.row, stored, m.syncId, cars.history, sink);
                    rep.drifts.add(lost + (wroteIt != null ? " stored on " + wroteIt : ""));
                    continue;
                }
                bytes += out.scheme.getSerializedSize();
                if (stored == null) continue;
                String entry = out.row.get("campaignId").s() + " on " + m.baseName + ": " + stored + " -> "
                        + out.syncId + " (" + driftReason(out) + ")";
                if (stored.equals(out.syncId)) {
                    rep.compared++;
                    rep.currentMatches++;
                    rep.comparedByBase.merge(m.baseName, 1, Integer::sum);
                    continue;
                }
                // A changed ID is pending only if this code gives back the stored ID on an earlier build in the
                // table (the car last synced there); otherwise it is drift. A JAR change reproduces neither.
                String wroteIt = earlierBuildThatGives(out.row, stored, m.syncId, cars.history, sink);
                if (wroteIt != null) {
                    rep.compared++;
                    rep.comparedByBase.merge(m.baseName, 1, Integer::sum);
                    rep.pendingManifestMove.add(entry + " stored on " + wroteIt);
                } else {
                    rep.drifts.add(entry);
                }
            }
            rep.bytesPerVin.put(vin, bytes);
        }
        return rep;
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
        AgentFeatures features = resolveFeatures();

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
     * Plans every resolved car with its own model's manifest ({@code LIVE_CAR_MANIFESTS_FILE}, required) and fails
     * per {@link #assertGate}: a sent row's sync ID differs from the one stored for that car's base (re-sends the
     * scheme, clears that car's buffers), a stored-ID row the car would now lose, inconsistent input files, or
     * nothing compared. Prints the largest per-car scheme list in bytes (informational).
     */
    @Test
    public void noSyncIdDrift() throws Exception {
        String rowsFile = System.getenv("LIVE_ROWS_FILE");
        String idsFile  = System.getenv("LIVE_MANIFEST_IDS_FILE");
        Assume.assumeTrue("LIVE_ROWS_FILE / LIVE_MANIFEST_IDS_FILE not set", rowsFile != null && idsFile != null);
        String carsFile = System.getenv("LIVE_CAR_MANIFESTS_FILE");
        assertCarManifestsPresent(carsFile);
        CarManifests cars = parseCarManifestsFile(carsFile);
        AgentFeatures features = resolveFeatures();

        JsonNode items = new ObjectMapper().readTree(new File(rowsFile)).get("Items");
        List<Map<String, AttributeValue>> runningRows = new ArrayList<>();
        for (JsonNode item : items) {
            Map<String, AttributeValue> row = toMap(item);
            if ("RUNNING".equals(row.containsKey("status") ? row.get("status").s() : "?")) runningRows.add(row);
        }

        DriftReport rep = perCarDrift(runningRows, cars, features);
        rep.notPlanned.forEach(n -> System.out.println("LIVE-ROWS NOT-PLANNED " + n));
        rep.inconsistent.forEach(n -> System.out.println("LIVE-ROWS INCONSISTENT " + n));
        rep.pendingManifestMove.forEach(n -> System.out.println("LIVE-ROWS PENDING-MANIFEST-MOVE " + n));
        rep.drifts.forEach(d -> System.out.println("LIVE-ROWS DRIFT " + d));
        rep.bytesPerVin.entrySet().stream().max(Map.Entry.comparingByValue()).ifPresent(e ->
                System.out.println("LIVE-ROWS largest-car-scheme-bytes vin=" + e.getKey() + " bytes=" + e.getValue()
                        + " (across " + rep.bytesPerVin.size() + " planned cars, " + runningRows.size()
                        + " RUNNING rows)"));
        System.out.println("LIVE-ROWS reproduced-by-base " + rep.comparedByBase);
        System.out.println("LIVE-ROWS planned-cars=" + rep.bytesPerVin.size() + " compared=" + rep.compared
                + " (current-build=" + rep.currentMatches + " earlier-build=" + (rep.compared - rep.currentMatches) + ")"
                + " pending-manifest-move=" + rep.pendingManifestMove.size() + " drifts=" + rep.drifts.size());
        assertGate(rep);
    }

    // ── Unit test: assertCarManifestsPresent helper (no env vars needed) ─────

    /** The drift gate fails closed without per-car manifests. MUTANT: the helper becomes a no-op (caught). */
    @Test
    public void carManifestsRequired_missingFails() {
        boolean threw = false;
        try {
            assertCarManifestsPresent(null);
        } catch (AssertionError e) {
            threw = true;
            assertTrue(e.getMessage(), e.getMessage().contains("LIVE_CAR_MANIFESTS_FILE"));
        }
        assertTrue("assertCarManifestsPresent(null) must throw AssertionError", threw);
        assertCarManifestsPresent("/tmp/car_manifests.json");
    }
}
