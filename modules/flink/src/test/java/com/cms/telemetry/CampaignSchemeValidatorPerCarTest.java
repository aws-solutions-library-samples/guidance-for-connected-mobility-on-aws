package com.cms.telemetry;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.io.InputStream;
import java.util.*;

import static org.junit.Assert.*;

/**
 * T4.2a: per-car NO_DECODABLE_SIGNALS validation and routing-vector coverage.
 *
 * <p>Must 1: direct unit tests for the new NO_DECODABLE_SIGNALS check and rule ordering.
 * Must 2: every routing vector whose expected code is CONDITION/FETCH/NO_DECODABLE or sent
 *         is validated directly with {@link CampaignSchemeValidator#validate} against
 *         the car's manifest signal IDs (RESTRICTED/LEGACY vectors are planForCar's concern
 *         and are skipped).
 */
public class CampaignSchemeValidatorPerCarTest {

    private static final ObjectMapper MAPPER = new ObjectMapper();

    // ── Helpers ───────────────────────────────────────────────────────────────

    private static Map<String, AttributeValue> row(String type, List<Integer> stc, String cond) {
        Map<String, AttributeValue> row = new LinkedHashMap<>();

        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type", AttributeValue.fromS(type));
        if ("TIME_BASED".equals(type)) {
            cs.put("periodMs", AttributeValue.fromN("10000"));
        } else {
            cs.put("conditionExpression", AttributeValue.fromS(cond));
        }
        row.put("collectionScheme", AttributeValue.fromM(cs));

        List<AttributeValue> stcList = new ArrayList<>();
        for (int id : stc) stcList.add(AttributeValue.fromN(String.valueOf(id)));
        row.put("signalsToCollect", AttributeValue.fromL(stcList));
        return row;
    }

    private static Map<String, AttributeValue> rowWithFetch(List<Integer> stc, int fetchSigId) {
        Map<String, AttributeValue> row = new LinkedHashMap<>();

        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type", AttributeValue.fromS("TIME_BASED"));
        cs.put("periodMs", AttributeValue.fromN("30000"));
        row.put("collectionScheme", AttributeValue.fromM(cs));

        List<AttributeValue> stcList = new ArrayList<>();
        for (int id : stc) stcList.add(AttributeValue.fromN(String.valueOf(id)));
        row.put("signalsToCollect", AttributeValue.fromL(stcList));

        Map<String, AttributeValue> fetchEntry = new LinkedHashMap<>();
        fetchEntry.put("signalId",             AttributeValue.fromN(String.valueOf(fetchSigId)));
        fetchEntry.put("functionName",         AttributeValue.fromS("DTC_QUERY"));
        fetchEntry.put("params",               AttributeValue.fromL(List.of(AttributeValue.fromN("1"))));
        fetchEntry.put("executionFrequencyMs", AttributeValue.fromN("30000"));
        fetchEntry.put("maxExecutionCount",    AttributeValue.fromN("0"));
        row.put("signalsToFetch", AttributeValue.fromL(List.of(AttributeValue.fromM(fetchEntry))));
        return row;
    }

    // ── Must 1: unit tests ────────────────────────────────────────────────────

    /**
     * M1-a: When no collected signal is decodable by the car's manifest,
     * validate() must refuse with NO_DECODABLE_SIGNALS.
     * Mutant: remove the check → test fails because result.isOk().
     */
    @Test
    public void noDecodableSignals_refused() {
        // Manifest has {1, 2, 3}; campaign collects {251} (not in manifest)
        Set<Integer> manifest = new HashSet<>(Arrays.asList(1, 2, 3));
        Map<String, AttributeValue> r = row("TIME_BASED", Arrays.asList(251), null);
        CampaignSchemeValidator.ValidationResult result =
                CampaignSchemeValidator.validate(r, manifest);
        assertFalse("must be refused when no collected signal is decodable", result.isOk());
        assertTrue("must carry NO_DECODABLE_SIGNALS code",
                result.errorCodes.contains(CampaignSchemeValidator.NO_DECODABLE_SIGNALS));
    }

    /**
     * M1-b: When at least one collected signal is decodable, the row is accepted;
     * undecodable signals appear in undecodableSignals as a warning (not a refusal).
     * Mutant: refuse when any signal is undecodable → test fails because result.isOk().
     */
    @Test
    public void someDecodableSignal_accepted_undecodableIsWarning() {
        // Manifest has {1, 2}; campaign collects {1, 251} — 1 is decodable, 251 is not
        Set<Integer> manifest = new HashSet<>(Arrays.asList(1, 2));
        Map<String, AttributeValue> r = row("TIME_BASED", Arrays.asList(1, 251), null);
        CampaignSchemeValidator.ValidationResult result =
                CampaignSchemeValidator.validate(r, manifest);
        assertTrue("must be accepted when at least one collected signal is decodable", result.isOk());
        assertEquals("undecodable 251 must appear as a warning",
                Collections.singletonList(251), result.undecodableSignals);
    }

    /**
     * M1-c: CONDITION_SIGNAL_UNDECODABLE beats NO_DECODABLE_SIGNALS.
     * When the condition signal is undecodable AND no collected signal is decodable,
     * the error must be CONDITION_SIGNAL_UNDECODABLE, not NO_DECODABLE_SIGNALS.
     * Mutant: check NO_DECODABLE_SIGNALS first → test fails because error code is wrong.
     */
    @Test
    public void conditionUndecodable_beatsNoDecodableSignals() {
        // Manifest has {1, 2}; condition uses signal 251 (not in manifest);
        // signalsToCollect = [251] (also not in manifest)
        Set<Integer> manifest = new HashSet<>(Arrays.asList(1, 2));
        Map<String, AttributeValue> r = row("CONDITION_BASED", Arrays.asList(251), "signal(251) > 10");
        CampaignSchemeValidator.ValidationResult result =
                CampaignSchemeValidator.validate(r, manifest);
        assertFalse("must be refused", result.isOk());
        assertTrue("CONDITION_SIGNAL_UNDECODABLE must beat NO_DECODABLE_SIGNALS",
                result.errorCodes.contains(CampaignSchemeValidator.CONDITION_SIGNAL_UNDECODABLE));
        assertFalse("NO_DECODABLE_SIGNALS must NOT be present when condition check fires first",
                result.errorCodes.contains(CampaignSchemeValidator.NO_DECODABLE_SIGNALS));
    }

    /**
     * M1-d: FETCH_SIGNAL_UNDECODABLE beats NO_DECODABLE_SIGNALS.
     * When a fetch entry is undecodable AND no collected signal is decodable,
     * the error must be FETCH_SIGNAL_UNDECODABLE, not NO_DECODABLE_SIGNALS.
     * Mutant: remove the codes.isEmpty() guard → both codes present → assertion fails.
     */
    @Test
    public void fetchUndecodable_beatsNoDecodableSignals() {
        // Manifest has {1, 2}; signalsToCollect = [901] (not in manifest);
        // fetch entry uses signal 901 (not in manifest) → FETCH_SIGNAL_UNDECODABLE
        Set<Integer> manifest = new HashSet<>(Arrays.asList(1, 2));
        Map<String, AttributeValue> r = rowWithFetch(Arrays.asList(901), 901);
        CampaignSchemeValidator.ValidationResult result =
                CampaignSchemeValidator.validate(r, manifest);
        assertFalse("must be refused", result.isOk());
        assertTrue("FETCH_SIGNAL_UNDECODABLE must beat NO_DECODABLE_SIGNALS",
                result.errorCodes.contains(CampaignSchemeValidator.FETCH_SIGNAL_UNDECODABLE));
        assertFalse("NO_DECODABLE_SIGNALS must NOT be present when fetch check fires",
                result.errorCodes.contains(CampaignSchemeValidator.NO_DECODABLE_SIGNALS));
    }

    // ── Must 2: routing-vector validation outcomes ────────────────────────────

    /**
     * M2: Routing vectors whose expected code is CONDITION/FETCH/NO_DECODABLE or sent
     * must match when validate() is called directly with the car's manifest IDs.
     * RESTRICTED and LEGACY_MANIFEST_ID vectors are planForCar's concern — skipped.
     */
    @Test
    public void routingVectors_validationOutcome_matchesExpected() throws Exception {
        InputStream is = getClass().getResourceAsStream("/campaign_model_routing_vectors.json");
        assertNotNull("campaign_model_routing_vectors.json must be on test classpath", is);
        JsonNode root     = MAPPER.readTree(is);
        JsonNode manifests = root.get("manifests");
        JsonNode vectors  = root.get("vectors");

        Set<String> SKIP_CODES = new HashSet<>(Arrays.asList("RESTRICTED", "LEGACY_MANIFEST_ID"));

        List<String> failures = new ArrayList<>();

        for (JsonNode vec : vectors) {
            String name    = vec.get("name").asText();
            JsonNode exp   = vec.get("expect");
            String expCode = exp.has("code") && !exp.get("code").isNull()
                    ? exp.get("code").asText() : null;

            if (expCode != null && SKIP_CODES.contains(expCode)) continue;  // planForCar's concern

            // Build car's manifest signal IDs
            String carKey = vec.get("car").asText();
            JsonNode mNode = manifests.get(carKey);
            Set<Integer> carManifest = new HashSet<>();
            for (JsonNode id : mNode.get("signalIds")) carManifest.add(id.asInt());

            // Build DDB row from content
            Map<String, AttributeValue> row = new LinkedHashMap<>();
            vec.get("content").fields().forEachRemaining(e -> row.put(e.getKey(), jsonToAv(e.getValue())));
            // Add campaignName from row section
            if (vec.get("row").has("campaignName")) {
                row.put("campaignName", AttributeValue.fromS(vec.get("row").get("campaignName").asText()));
            }

            CampaignSchemeValidator.ValidationResult result =
                    CampaignSchemeValidator.validate(row, carManifest);

            try {
                if (expCode == null) {
                    // Expect accepted (sent=true means no validation refusal from D5 rule 3)
                    assertTrue("vector [" + name + "]: expected no validation error (sent=true), got "
                            + result.errorCodes, result.isOk());
                } else {
                    assertFalse("vector [" + name + "]: expected refusal " + expCode
                            + " but got ok=true", result.isOk());
                    assertTrue("vector [" + name + "]: expected error " + expCode
                            + " but got " + result.errorCodes,
                            result.errorCodes.contains(expCode));
                }
            } catch (AssertionError ae) {
                failures.add("[" + name + "]: " + ae.getMessage());
            }
        }

        if (!failures.isEmpty()) {
            fail(failures.size() + " routing vector(s) failed:\n" + String.join("\n", failures));
        }
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    private static AttributeValue jsonToAv(JsonNode n) {
        if (n == null || n.isNull() || n.isMissingNode()) return AttributeValue.fromNul(true);
        if (n.isTextual())   return AttributeValue.fromS(n.asText());
        if (n.isNumber())    return AttributeValue.fromN(n.asText());
        if (n.isBoolean())   return AttributeValue.fromBool(n.asBoolean());
        if (n.isArray()) {
            List<AttributeValue> list = new ArrayList<>();
            for (JsonNode elem : n) list.add(jsonToAv(elem));
            return AttributeValue.fromL(list);
        }
        if (n.isObject()) {
            Map<String, AttributeValue> map = new LinkedHashMap<>();
            n.fields().forEachRemaining(e -> map.put(e.getKey(), jsonToAv(e.getValue())));
            return AttributeValue.fromM(map);
        }
        return AttributeValue.fromS(n.asText());
    }
}
