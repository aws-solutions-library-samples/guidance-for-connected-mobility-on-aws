package com.cms.telemetry;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.BeforeClass;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.io.InputStream;
import java.util.*;

import static org.junit.Assert.*;

/**
 * Loads the shared validation vectors from
 * {@code src/test/resources/campaign_validation_vectors.json} and runs every
 * non-{@code apiOnly} content case through {@link CampaignSchemeValidator}.
 *
 * <p>All failures within a single {@code @Test} method are collected and
 * reported together so that one bad case does not hide the rest.
 *
 * <p>Vector conversion rules (from the JSON {@code _about} comment):
 * <ul>
 *   <li>JSON number → DynamoDB N (string representation)
 *   <li>JSON string → DynamoDB S
 *   <li>JSON boolean → DynamoDB BOOL
 *   <li>JSON array → DynamoDB L
 *   <li>JSON object → DynamoDB M
 * </ul>
 */
public class CampaignSchemeValidatorTest {

    private static Set<Integer>              MANIFEST_IDS;
    private static Set<Integer>              CATALOG_IDS;
    private static List<JsonNode>            CONTENT_CASES;
    private static JsonNode                  VECTORS_ROOT;
    private static final ObjectMapper        MAPPER = new ObjectMapper();

    @BeforeClass
    public static void loadVectors() throws Exception {
        InputStream is = CampaignSchemeValidatorTest.class.getClassLoader()
                .getResourceAsStream("campaign_validation_vectors.json");
        assertNotNull("campaign_validation_vectors.json not found on classpath", is);
        VECTORS_ROOT = MAPPER.readTree(is);

        // Build manifest signal-ID set
        MANIFEST_IDS = new HashSet<>();
        for (JsonNode n : VECTORS_ROOT.get("manifestSignalIds")) {
            MANIFEST_IDS.add(n.intValue());
        }

        // Build catalog signal-ID set (all known signals; superset of manifest)
        CATALOG_IDS = new HashSet<>();
        if (VECTORS_ROOT.has("catalogSignalIds")) {
            for (JsonNode n : VECTORS_ROOT.get("catalogSignalIds")) {
                CATALOG_IDS.add(n.intValue());
            }
        }

        // Collect content cases (skip apiOnly, since=="2a", and since=="s4"/"p481" — the latter are tested by testContentCasesS4)
        CONTENT_CASES = new ArrayList<>();
        for (JsonNode c : VECTORS_ROOT.get("contents")) {
            if (c.has("apiOnly") && c.get("apiOnly").booleanValue()) continue;
            if (c.has("since") && "2a".equals(c.get("since").asText())) continue;
            if (c.has("since") && "s4".equals(c.get("since").asText())) continue;
            if (c.has("since") && "p481".equals(c.get("since").asText())) continue;
            CONTENT_CASES.add(c);
        }
        assertFalse("No non-apiOnly content cases found", CONTENT_CASES.isEmpty());
    }

    // ── Content cases ─────────────────────────────────────────────────────────

    @Test
    public void testAllContentCases() {
        List<String> failures = new ArrayList<>();

        for (JsonNode c : CONTENT_CASES) {
            String name        = c.get("name").asText();
            JsonNode contentNode = c.get("content");
            boolean expectOk   = c.get("ok").booleanValue();

            Map<String, AttributeValue> row = toAttributeMap(contentNode);
            CampaignSchemeValidator.ValidationResult result =
                    CampaignSchemeValidator.validate(row, MANIFEST_IDS);

            if (expectOk) {
                if (!result.isOk()) {
                    failures.add("Case '" + name + "': expected OK but got errors: "
                                         + result.errorCodes);
                    continue;
                }
                // Check undecodable
                if (c.has("undecodable")) {
                    Set<Integer> expectedUndecodable = new HashSet<>();
                    for (JsonNode id : c.get("undecodable")) {
                        expectedUndecodable.add(id.intValue());
                    }
                    if (!expectedUndecodable.equals(new HashSet<>(result.undecodableSignals))) {
                        failures.add("Case '" + name + "': wrong undecodableSignals — expected "
                                             + expectedUndecodable + " but got "
                                             + result.undecodableSignals);
                    }
                }
                // Check duplicates (warning, not refusal)
                if (c.has("duplicates")) {
                    Set<Integer> expectedDups = new HashSet<>();
                    for (JsonNode id : c.get("duplicates")) {
                        expectedDups.add(id.intValue());
                    }
                    if (!expectedDups.equals(new HashSet<>(result.duplicateSignals))) {
                        failures.add("Case '" + name + "': wrong duplicateSignals — expected "
                                             + expectedDups + " but got "
                                             + result.duplicateSignals);
                    }
                }
                // Check normalizedSignals (ordered, first-occurrence-wins)
                if (c.has("normalizedSignals")) {
                    List<Integer> expectedNorm = new ArrayList<>();
                    for (JsonNode id : c.get("normalizedSignals")) {
                        expectedNorm.add(id.intValue());
                    }
                    if (!expectedNorm.equals(result.normalizedSignals)) {
                        failures.add("Case '" + name + "': wrong normalizedSignals — expected "
                                             + expectedNorm + " but got "
                                             + result.normalizedSignals);
                    }
                }
            } else {
                if (result.isOk()) {
                    failures.add("Case '" + name + "': expected refusal but got OK");
                    continue;
                }
                String expectedCode = c.get("code").asText();
                if (!result.errorCodes.contains(expectedCode)) {
                    failures.add("Case '" + name + "': expected error code '" + expectedCode
                                         + "' but got: " + result.errorCodes);
                }
            }
        }

        assertTrue("Content case failures (" + failures.size() + "):\n"
                           + String.join("\n", failures),
                   failures.isEmpty());
    }

    // ── Condition-only cases (from "conditions" array) ────────────────────────

    @Test
    public void testConditionCases() throws Exception {
        List<String> failures = new ArrayList<>();

        for (JsonNode c : VECTORS_ROOT.get("conditions")) {
            // Stage 2a: skip cases without a signalId — these are compound/complex
            // expressions that stage 1 didn't support and are now tested by
            // testConditionTreeOk/testConditionTreeError via ConditionParser directly.
            if (!c.has("signalId")) continue;

            String  expr     = c.get("expr").asText();
            boolean expectOk = c.get("ok").booleanValue();

            Map<String, AttributeValue> row = buildConditionRow(expr);
            CampaignSchemeValidator.ValidationResult result =
                    CampaignSchemeValidator.validate(row, MANIFEST_IDS);

            if (expectOk) {
                if (!result.isOk()) {
                    failures.add("Condition '" + expr + "': expected OK but got: "
                                         + result.errorCodes);
                    continue;
                }
                if (result.condition == null) {
                    failures.add("Condition '" + expr + "': parsed condition should be non-null");
                    continue;
                }
                int    expectedSigId = c.get("signalId").intValue();
                String expectedOp    = c.get("op").asText();
                double expectedVal   = c.get("value").doubleValue();
                if (expectedSigId != result.condition.signalId) {
                    failures.add("Condition '" + expr + "': signalId expected " + expectedSigId
                                         + " got " + result.condition.signalId);
                }
                if (!expectedOp.equals(result.condition.op)) {
                    failures.add("Condition '" + expr + "': op expected '" + expectedOp
                                         + "' got '" + result.condition.op + "'");
                }
                if (Math.abs(expectedVal - result.condition.value) > 1e-10) {
                    failures.add("Condition '" + expr + "': value expected " + expectedVal
                                         + " got " + result.condition.value);
                }
            } else {
                if (result.isOk()) {
                    failures.add("Condition '" + expr + "': expected refusal but got OK");
                    continue;
                }
                String expectedCode = c.get("code").asText();
                if (!result.errorCodes.contains(expectedCode)) {
                    failures.add("Condition '" + expr + "': expected '" + expectedCode
                                         + "' but got: " + result.errorCodes);
                }
            }
        }

        assertTrue("Condition case failures (" + failures.size() + "):\n"
                           + String.join("\n", failures),
                   failures.isEmpty());
    }

    // ── FWE option keys (from "fweOptionKeys" array) ──────────────────────────
    // Each key must be refused as FWE_OPTION_UNSUPPORTED both at content level
    // and inside collectionScheme.

    @Test
    public void testFweOptionKeySetEqualsVectorList() {
        Set<String> fromVectors = new TreeSet<>();
        for (JsonNode k : VECTORS_ROOT.get("fweOptionKeys")) fromVectors.add(k.asText());
        assertEquals(fromVectors, new TreeSet<>(CampaignSchemeValidator.FWE_OPTIONS));
    }

    @Test
    public void testFweOptionKeys() {
        List<String> failures = new ArrayList<>();

        for (JsonNode keyNode : VECTORS_ROOT.get("fweOptionKeys")) {
            String key = keyNode.asText();

            // — Content level —
            Map<String, AttributeValue> contentRow = buildValidTimeBased();
            contentRow.put(key, AttributeValue.builder().s("dummy").build());
            CampaignSchemeValidator.ValidationResult r1 =
                    CampaignSchemeValidator.validate(contentRow, MANIFEST_IDS);
            if (r1.isOk() || !r1.errorCodes.contains(CampaignSchemeValidator.FWE_OPTION_UNSUPPORTED)) {
                failures.add("Content-level key '" + key
                                     + "': expected FWE_OPTION_UNSUPPORTED, got " + r1.errorCodes);
            }

            // — Scheme level —
            Map<String, AttributeValue> cs = new LinkedHashMap<>();
            cs.put("type",     AttributeValue.builder().s("TIME_BASED").build());
            cs.put("periodMs", AttributeValue.builder().n("30000").build());
            cs.put(key,        AttributeValue.builder().s("dummy").build());

            Map<String, AttributeValue> schemeRow = new LinkedHashMap<>();
            schemeRow.put("collectionScheme", AttributeValue.builder().m(cs).build());
            schemeRow.put("signalsToCollect", AttributeValue.builder().l(
                    Collections.singletonList(AttributeValue.builder().n("1").build())).build());
            CampaignSchemeValidator.ValidationResult r2 =
                    CampaignSchemeValidator.validate(schemeRow, MANIFEST_IDS);
            if (r2.isOk() || !r2.errorCodes.contains(CampaignSchemeValidator.FWE_OPTION_UNSUPPORTED)) {
                failures.add("Scheme-level key '" + key
                                     + "': expected FWE_OPTION_UNSUPPORTED, got " + r2.errorCodes);
            }
        }

        assertTrue("FWE option key failures (" + failures.size() + "):\n"
                           + String.join("\n", failures),
                   failures.isEmpty());
    }

    // ── Name validation (from "names" array) ──────────────────────────────────

    @Test
    public void testNameValidation() {
        List<String> failures = new ArrayList<>();

        for (JsonNode c : VECTORS_ROOT.get("names")) {
            String  name     = c.get("name").asText();
            boolean expectOk = c.get("ok").booleanValue();
            String  result   = CampaignSchemeValidator.validateName(name);

            if (expectOk) {
                if (result != null) {
                    failures.add("Name '" + name + "': expected OK but got '" + result + "'");
                }
            } else {
                String expectedCode = c.get("code").asText();
                if (!expectedCode.equals(result)) {
                    failures.add("Name '" + name + "': expected '" + expectedCode
                                         + "' but got '" + result + "'");
                }
            }
        }

        assertTrue("Name validation failures (" + failures.size() + "):\n"
                           + String.join("\n", failures),
                   failures.isEmpty());
    }

    // ── 2a: condition tree and depth via ConditionParser (red phase) ──────────

    /**
     * Verifies tree structure and built depth for every accepted condition in the
     * "conditions" array that carries a {@code tree} field.
     *
     * <p>Uses reflection so the file compiles while {@code ConditionParser} is absent.
     * While absent, every case fails with the message "not implemented (red phase)".
     */
    @Test
    public void testConditionTreeOk() throws Exception {
        // Load string signal IDs from the vector
        Set<Integer> stringIds = new HashSet<>();
        if (VECTORS_ROOT.has("stringSignalIds")) {
            for (JsonNode n : VECTORS_ROOT.get("stringSignalIds")) stringIds.add(n.intValue());
        }

        Class<?> parserClass;
        try {
            parserClass = Class.forName("com.cms.telemetry.ConditionParser");
        } catch (ClassNotFoundException e) {
            fail("not implemented (red phase): com.cms.telemetry.ConditionParser not found");
            return;
        }

        java.lang.reflect.Method parseMethod = parserClass.getMethod(
                "parse", String.class, Set.class, Set.class);

        List<String> failures = new ArrayList<>();
        for (JsonNode c : VECTORS_ROOT.get("conditions")) {
            if (!c.get("ok").booleanValue() || !c.has("tree")) continue;
            String expr = c.get("expr").asText();
            JsonNode expectedTree  = c.get("tree");
            int      expectedDepth = c.get("depth").intValue();

            Object result;
            try {
                result = parseMethod.invoke(null, expr, MANIFEST_IDS, stringIds);
            } catch (Exception ex) {
                failures.add("Condition '" + expr + "': parse threw " + ex.getCause());
                continue;
            }

            // result is a ConditionAst; use its toTreeJson() and builtDepth() methods
            try {
                String treeJson = (String) result.getClass()
                        .getMethod("toTreeJson").invoke(result);
                int depth = (int) result.getClass()
                        .getMethod("builtDepth").invoke(result);

                JsonNode gotTree = MAPPER.readTree(treeJson);
                if (!treesEqual(expectedTree, gotTree)) {
                    failures.add("Condition '" + expr + "':\n  expected tree: "
                            + expectedTree + "\n  got:           " + gotTree);
                }
                if (depth != expectedDepth) {
                    failures.add("Condition '" + expr + "': expected depth "
                            + expectedDepth + " got " + depth);
                }
            } catch (Exception ex) {
                failures.add("Condition '" + expr + "': AST method threw " + ex);
            }
        }

        assertTrue("Condition tree OK failures (" + failures.size() + "):\n"
                + String.join("\n", failures), failures.isEmpty());
    }

    /**
     * Verifies that every refused condition in the "conditions" array produces the
     * expected error code when parsed through {@link com.cms.telemetry.ConditionParser}.
     *
     * <p>Uses reflection so the file compiles while {@code ConditionParser} is absent.
     */
    @Test
    public void testConditionTreeError() throws Exception {
        Set<Integer> stringIds = new HashSet<>();
        if (VECTORS_ROOT.has("stringSignalIds")) {
            for (JsonNode n : VECTORS_ROOT.get("stringSignalIds")) stringIds.add(n.intValue());
        }

        Class<?> parserClass;
        try {
            parserClass = Class.forName("com.cms.telemetry.ConditionParser");
        } catch (ClassNotFoundException e) {
            fail("not implemented (red phase): com.cms.telemetry.ConditionParser not found");
            return;
        }

        java.lang.reflect.Method parseMethod = parserClass.getMethod(
                "parse", String.class, Set.class, Set.class);

        List<String> failures = new ArrayList<>();
        for (JsonNode c : VECTORS_ROOT.get("conditions")) {
            if (c.get("ok").booleanValue() || !c.has("code")) continue;
            String expr         = c.get("expr").asText();
            String expectedCode = c.get("code").asText();

            try {
                Object result = parseMethod.invoke(null, expr, MANIFEST_IDS, stringIds);
                // If no exception, check whether result signals an error
                boolean isError = (boolean) result.getClass()
                        .getMethod("isError").invoke(result);
                if (!isError) {
                    failures.add("Condition '" + expr + "': expected error '" + expectedCode
                            + "' but parse succeeded");
                    continue;
                }
                String gotCode = (String) result.getClass()
                        .getMethod("errorCode").invoke(result);
                if (!expectedCode.equals(gotCode)) {
                    failures.add("Condition '" + expr + "': expected code '" + expectedCode
                            + "' got '" + gotCode + "'");
                }
            } catch (java.lang.reflect.InvocationTargetException ex) {
                // ConditionParser.parse may throw a checked ConditionParseException
                Throwable cause = ex.getCause();
                // Try to read a 'code' field from the exception
                try {
                    String gotCode = (String) cause.getClass()
                            .getMethod("getCode").invoke(cause);
                    if (!expectedCode.equals(gotCode)) {
                        failures.add("Condition '" + expr + "': expected code '"
                                + expectedCode + "' got '" + gotCode + "'");
                    }
                } catch (Exception inner) {
                    failures.add("Condition '" + expr + "': threw unexpected "
                            + cause.getClass().getSimpleName() + ": " + cause.getMessage());
                }
            } catch (Exception ex) {
                failures.add("Condition '" + expr + "': reflection threw " + ex);
            }
        }

        assertTrue("Condition tree error failures (" + failures.size() + "):\n"
                + String.join("\n", failures), failures.isEmpty());
    }

    // ── 2a: content cases via new validate(Map, Set, Set, AgentFeatures) overload ──────────

    /**
     * Runs every {@code "since": "2a"} content case through the new
     * {@code CampaignSchemeValidator.validate(Map, Set, Set, AgentFeatures)} overload.
     * Uses reflection so this file compiles while {@code AgentFeatures} is absent.
     * While absent, every case fails with "not implemented (red phase)".
     */
    @Test
    public void testContentCases2a() throws Exception {
        Class<?> agentFeaturesClass;
        try {
            agentFeaturesClass = Class.forName("com.cms.telemetry.AgentFeatures");
        } catch (ClassNotFoundException e) {
            fail("not implemented (red phase): com.cms.telemetry.AgentFeatures not found");
            return;
        }

        java.lang.reflect.Method validateMethod;
        try {
            validateMethod = CampaignSchemeValidator.class.getMethod(
                    "validate", Map.class, Set.class, Set.class, Set.class, agentFeaturesClass);
        } catch (NoSuchMethodException e) {
            fail("not implemented (red phase): CampaignSchemeValidator.validate(Map,Set,Set,Set,AgentFeatures) not found");
            return;
        }

        Set<Integer> stringIds = new HashSet<>();
        if (VECTORS_ROOT.has("stringSignalIds")) {
            for (JsonNode n : VECTORS_ROOT.get("stringSignalIds")) stringIds.add(n.intValue());
        }

        List<String> failures = new ArrayList<>();

        for (JsonNode c : VECTORS_ROOT.get("contents")) {
            if (!c.has("since") || !"2a".equals(c.get("since").asText())) continue;
            if (c.has("apiOnly") && c.get("apiOnly").booleanValue()) continue;

            String  name     = c.get("name").asText();
            boolean expectOk = c.get("ok").booleanValue();

            // For cases that carry a "campaignName" at the case level, embed it into the content.
            JsonNode contentNode = c.get("content");
            Map<String, AttributeValue> row = toAttributeMap(contentNode);
            if (c.has("campaignName")) {
                row.put("campaignName", AttributeValue.builder().s(c.get("campaignName").asText()).build());
            }

            Object features = buildAgentFeatures(agentFeaturesClass, c.has("features") ? c.get("features") : null);

            CampaignSchemeValidator.ValidationResult result;
            try {
                result = (CampaignSchemeValidator.ValidationResult)
                        validateMethod.invoke(null, row, MANIFEST_IDS, stringIds, CATALOG_IDS, features);
            } catch (java.lang.reflect.InvocationTargetException ex) {
                failures.add("Case '" + name + "': validate threw " + ex.getCause());
                continue;
            }

            if (expectOk) {
                if (!result.isOk()) {
                    failures.add("Case '" + name + "': expected OK but got errors: " + result.errorCodes);
                }
            } else {
                if (result.isOk()) {
                    failures.add("Case '" + name + "': expected refusal but got OK");
                    continue;
                }
                String expectedCode = c.get("code").asText();
                if (!result.errorCodes.contains(expectedCode)) {
                    failures.add("Case '" + name + "': expected error code '" + expectedCode
                                         + "' but got: " + result.errorCodes);
                }
            }
        }

        assertTrue("2a content case failures (" + failures.size() + "):\n"
                           + String.join("\n", failures),
                   failures.isEmpty());
    }

    // ── s4: stage-4 content cases ─────────────────────────────────────────────

    /**
     * Runs every {@code "since": "s4"} content case through the full 5-arg
     * {@code CampaignSchemeValidator.validate} with the case's declared features.
     *
     * <p>For ok=true cases also checks any declared {@code "warnings"}.
     */
    @Test
    public void testContentCasesS4() throws Exception {
        Class<?> agentFeaturesClass;
        try {
            agentFeaturesClass = Class.forName("com.cms.telemetry.AgentFeatures");
        } catch (ClassNotFoundException e) {
            fail("not implemented: com.cms.telemetry.AgentFeatures not found");
            return;
        }

        java.lang.reflect.Method validateMethod;
        try {
            validateMethod = CampaignSchemeValidator.class.getMethod(
                    "validate", Map.class, Set.class, Set.class, Set.class, agentFeaturesClass);
        } catch (NoSuchMethodException e) {
            fail("not implemented: CampaignSchemeValidator.validate(Map,Set,Set,Set,AgentFeatures) not found");
            return;
        }

        Set<Integer> stringIds = new HashSet<>();
        if (VECTORS_ROOT.has("stringSignalIds")) {
            for (JsonNode n : VECTORS_ROOT.get("stringSignalIds")) stringIds.add(n.intValue());
        }

        List<String> failures = new ArrayList<>();
        int p481Count = 0;

        for (JsonNode c : VECTORS_ROOT.get("contents")) {
            // p481 (python custom functions) cases need the features map too, so they run here.
            if (!c.has("since")) continue;
            String since = c.get("since").asText();
            if (!"s4".equals(since) && !"p481".equals(since)) continue;
            if (c.has("apiOnly") && c.get("apiOnly").booleanValue()) continue;

            String  name     = c.get("name").asText();
            boolean expectOk = c.get("ok").booleanValue();
            if ("p481".equals(since)) p481Count++;

            Map<String, AttributeValue> row = toAttributeMap(c.get("content"));
            if (c.has("campaignName")) {
                row.put("campaignName", AttributeValue.builder().s(c.get("campaignName").asText()).build());
            }

            Object features;
            try {
                features = buildAgentFeaturesS4(agentFeaturesClass,
                                                c.has("features") ? c.get("features") : null);
            } catch (Exception e) {
                failures.add("Case '" + name + "': buildAgentFeaturesS4 threw " + e);
                continue;
            }

            CampaignSchemeValidator.ValidationResult result;
            try {
                result = (CampaignSchemeValidator.ValidationResult)
                        validateMethod.invoke(null, row, MANIFEST_IDS, stringIds, CATALOG_IDS, features);
            } catch (java.lang.reflect.InvocationTargetException ex) {
                failures.add("Case '" + name + "': validate threw " + ex.getCause());
                continue;
            }

            if (expectOk) {
                if (!result.isOk()) {
                    failures.add("Case '" + name + "': expected OK but got errors: " + result.errorCodes);
                    continue;
                }
                if (c.has("warnings")) {
                    Set<String> expectedWarnings = new HashSet<>();
                    for (JsonNode w : c.get("warnings")) expectedWarnings.add(w.asText());
                    Set<String> gotWarnings = new HashSet<>(result.warningCodes);
                    if (!expectedWarnings.equals(gotWarnings)) {
                        failures.add("Case '" + name + "': expected warnings " + expectedWarnings
                                     + " but got: " + gotWarnings);
                    }
                } else {
                    // S3: ok cases that list no warnings must produce none.
                    // MUTANT-CHECK-S3: a mutant that adds spurious warnings to ok cases is caught ✓
                    if (!result.warningCodes.isEmpty()) {
                        failures.add("Case '" + name + "': expected no warnings but got: "
                                     + result.warningCodes);
                    }
                }
            } else {
                if (result.isOk()) {
                    failures.add("Case '" + name + "': expected refusal but got OK");
                    continue;
                }
                String expectedCode = c.get("code").asText();
                if (!result.errorCodes.contains(expectedCode)) {
                    failures.add("Case '" + name + "': expected error code '" + expectedCode
                                 + "' but got: " + result.errorCodes);
                }
            }
        }

        assertTrue("s4 content case failures (" + failures.size() + "):\n"
                   + String.join("\n", failures),
                   failures.isEmpty());
        assertTrue("no p481 (python custom function) content cases ran", p481Count > 0);
    }

    // ── 2a: renamedOptionKeys parity ──────────────────────────────────────────
    /**
     * Verifies that the validator's RENAMED_OPTIONS set matches the vector's
     */
    @Test
    public void testRenamedOptionKeySetEqualsVectorList() {
        Set<String> fromVectors = new TreeSet<>();
        for (JsonNode k : VECTORS_ROOT.get("renamedOptionKeys")) fromVectors.add(k.asText());

        Set<String> fromValidator = new TreeSet<>();
        try {
            java.lang.reflect.Field f = CampaignSchemeValidator.class.getField("RENAMED_OPTIONS");
            @SuppressWarnings("unchecked")
            java.util.Collection<String> col = (java.util.Collection<String>) f.get(null);
            fromValidator.addAll(col);
        } catch (Exception e) {
            fail("not implemented (red phase): CampaignSchemeValidator.RENAMED_OPTIONS not found: " + e);
            return;
        }
        assertEquals(fromVectors, fromValidator);
    }

    /**
     * Verifies that every key in {@code renamedOptionKeys} inside {@code collectionScheme}
     * produces {@code OPTION_RENAMED} (red phase: fails until T3.2 implements the split).
     */
    @Test
    public void testRenamedOptionKeysInsideSchemeRefused() {
        List<String> failures = new ArrayList<>();

        for (JsonNode keyNode : VECTORS_ROOT.get("renamedOptionKeys")) {
            String key = keyNode.asText();

            Map<String, AttributeValue> cs = new LinkedHashMap<>();
            cs.put("type",     AttributeValue.builder().s("TIME_BASED").build());
            cs.put("periodMs", AttributeValue.builder().n("30000").build());
            cs.put(key,        AttributeValue.builder().s("dummy").build());

            Map<String, AttributeValue> row = new LinkedHashMap<>();
            row.put("collectionScheme", AttributeValue.builder().m(cs).build());
            row.put("signalsToCollect", AttributeValue.builder().l(
                    Collections.singletonList(AttributeValue.builder().n("1").build())).build());

            CampaignSchemeValidator.ValidationResult r = CampaignSchemeValidator.validate(row, MANIFEST_IDS);
            if (r.isOk() || !r.errorCodes.contains("OPTION_RENAMED")) {
                failures.add("key '" + key + "': expected OPTION_RENAMED, got " + r.errorCodes);
            }
        }

        assertTrue("renamedOptionKey failures (" + failures.size() + "):\n"
                           + String.join("\n", failures),
                   failures.isEmpty());
    }

    // ── 2a: placementOptionKeys parity ────────────────────────────────────────

    /**
     * Verifies that the validator's PLACEMENT_OPTIONS set matches the vector's
     * {@code placementOptionKeys} list (red phase: fails until T3.2 adds the field).
     */
    @Test
    public void testPlacementOptionKeySetEqualsVectorList() {
        Set<String> fromVectors = new TreeSet<>();
        for (JsonNode k : VECTORS_ROOT.get("placementOptionKeys")) fromVectors.add(k.asText());

        Set<String> fromValidator = new TreeSet<>();
        try {
            java.lang.reflect.Field f = CampaignSchemeValidator.class.getField("PLACEMENT_OPTIONS");
            @SuppressWarnings("unchecked")
            java.util.Collection<String> col = (java.util.Collection<String>) f.get(null);
            fromValidator.addAll(col);
        } catch (Exception e) {
            fail("not implemented (red phase): CampaignSchemeValidator.PLACEMENT_OPTIONS not found: " + e);
            return;
        }
        assertEquals(fromVectors, fromValidator);
    }

    /**
     * Verifies that every key in {@code placementOptionKeys} at content top level
     * produces {@code OPTION_PLACEMENT} (red phase: fails until T3.2 implements the split).
     */
    @Test
    public void testPlacementOptionKeysAtContentLevelRefused() {
        List<String> failures = new ArrayList<>();

        for (JsonNode keyNode : VECTORS_ROOT.get("placementOptionKeys")) {
            String key = keyNode.asText();

            Map<String, AttributeValue> row = buildValidTimeBased();
            row.put(key, AttributeValue.builder().s("dummy").build());

            CampaignSchemeValidator.ValidationResult r = CampaignSchemeValidator.validate(row, MANIFEST_IDS);
            if (r.isOk() || !r.errorCodes.contains("OPTION_PLACEMENT")) {
                failures.add("key '" + key + "': expected OPTION_PLACEMENT, got " + r.errorCodes);
            }
        }

        assertTrue("placementOptionKey failures (" + failures.size() + "):\n"
                           + String.join("\n", failures),
                   failures.isEmpty());
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    /**
     * Builds an {@code AgentFeatures} instance via reflection from a "features" JSON node.
     * Absent node or absent fields → all false (uses the 3-arg constructor).
     * Constructor: {@code AgentFeatures(boolean customFunctionExamples, boolean namedSignalInterface, boolean storeAndForward)}.
     */
    private static Object buildAgentFeatures(Class<?> cls, JsonNode featuresNode) throws Exception {
        boolean customFn    = featuresNode != null && featuresNode.has("custom_function_examples")
                              && featuresNode.get("custom_function_examples").booleanValue();
        boolean namedSignal = featuresNode != null && featuresNode.has("named_signal_interface")
                              && featuresNode.get("named_signal_interface").booleanValue();
        boolean storeAndFwd = featuresNode != null && featuresNode.has("store_and_forward")
                              && featuresNode.get("store_and_forward").booleanValue();
        return cls.getConstructor(boolean.class, boolean.class, boolean.class)
                  .newInstance(customFn, namedSignal, storeAndFwd);
    }

    /**
     * Builds an {@code AgentFeatures} instance for s4 and p481 cases: uses the 13-arg constructor
     * and reads the 5 stage-4 flags and python_custom_functions from the "features" JSON node.
     */
    private static Object buildAgentFeaturesS4(Class<?> cls, JsonNode featuresNode) throws Exception {
        boolean customFn        = featuresNode != null && featuresNode.has("custom_function_examples")
                                  && featuresNode.get("custom_function_examples").booleanValue();
        boolean namedSignal     = featuresNode != null && featuresNode.has("named_signal_interface")
                                  && featuresNode.get("named_signal_interface").booleanValue();
        boolean storeAndFwd     = featuresNode != null && featuresNode.has("store_and_forward")
                                  && featuresNode.get("store_and_forward").booleanValue();
        boolean obdPids         = featuresNode != null && featuresNode.has("obd_pids")
                                  && featuresNode.get("obd_pids").booleanValue();
        boolean someipCollection = featuresNode != null && featuresNode.has("someip_collection")
                                  && featuresNode.get("someip_collection").booleanValue();
        boolean udsDtcFetch     = featuresNode != null && featuresNode.has("uds_dtc_fetch")
                                  && featuresNode.get("uds_dtc_fetch").booleanValue();
        boolean condBasedFetch  = featuresNode != null && featuresNode.has("condition_based_fetch")
                                  && featuresNode.get("condition_based_fetch").booleanValue();
        boolean inclActiveDtcs  = featuresNode != null && featuresNode.has("include_active_dtcs")
                                  && featuresNode.get("include_active_dtcs").booleanValue();
        boolean pythonFns       = featuresNode != null && featuresNode.has("python_custom_functions")
                                  && featuresNode.get("python_custom_functions").booleanValue();
        return cls.getConstructor(
                boolean.class, boolean.class, boolean.class,
                long.class, long.class, long.class, int.class,
                boolean.class, boolean.class, boolean.class, boolean.class, boolean.class,
                boolean.class)
                .newInstance(
                        customFn, namedSignal, storeAndFwd,
                        104_857_600L, 524_288_000L, 2_592_000L, 3_000,
                        obdPids, someipCollection, udsDtcFetch, condBasedFetch, inclActiveDtcs,
                        pythonFns);
    }

    /**
     * Compares two Jackson JsonNodes structurally, treating numeric values with
     * tolerance 1e-9 so that {@code 0.3} and {@code 0.3 + 1e-12} compare equal.
     */
    private static boolean treesEqual(JsonNode a, JsonNode b) {
        if (a.getNodeType() != b.getNodeType()) return false;
        if (a.isObject()) {
            if (a.size() != b.size()) return false;
            Iterator<Map.Entry<String, JsonNode>> it = a.fields();
            while (it.hasNext()) {
                Map.Entry<String, JsonNode> e = it.next();
                if (!b.has(e.getKey())) return false;
                if (!treesEqual(e.getValue(), b.get(e.getKey()))) return false;
            }
            return true;
        }
        if (a.isArray()) {
            if (a.size() != b.size()) return false;
            for (int i = 0; i < a.size(); i++) {
                if (!treesEqual(a.get(i), b.get(i))) return false;
            }
            return true;
        }
        if (a.isNumber()) {
            return Math.abs(a.doubleValue() - b.doubleValue()) < 1e-9;
        }
        return a.equals(b);
    }

    /**
     * Builds a minimal valid TIME_BASED row (useful as a baseline for mutation tests).
     */
    private static Map<String, AttributeValue> buildValidTimeBased() {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type",     AttributeValue.builder().s("TIME_BASED").build());
        cs.put("periodMs", AttributeValue.builder().n("30000").build());

        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("collectionScheme", AttributeValue.builder().m(cs).build());
        row.put("signalsToCollect", AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().n("1").build())).build());
        return row;
    }

    /**
     * Builds a minimal CONDITION_BASED row that is otherwise valid, exercising
     * only the condition-expression parsing rules. The signal 40 is in the
     * manifest so condition-signal checks pass for valid expressions.
     */
    private static Map<String, AttributeValue> buildConditionRow(String expr) {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type", AttributeValue.builder().s("CONDITION_BASED").build());
        cs.put("conditionExpression", AttributeValue.builder().s(expr).build());

        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("collectionScheme", AttributeValue.builder().m(cs).build());
        // Collect every non-OBD, non-SOME/IP manifest signal (so the condition's signal is always
        // collected). OBD (1000–1255, 2000–6095) and SOME/IP 1300–1346 are excluded because those require
        // feature flags (obdPids / someipCollection); condition-parsing tests don't set them.
        List<AttributeValue> collected = new ArrayList<>();
        for (int id : new java.util.TreeSet<>(MANIFEST_IDS)) {
            if (CampaignSchemeValidator.isObdSignal(id)) continue; // OBD — need obdPids feature
            if (id >= 1300 && id <= 1346) continue; // SOME/IP   — need someipCollection feature
            collected.add(AttributeValue.builder().n(Integer.toString(id)).build());
        }
        row.put("signalsToCollect", AttributeValue.builder().l(collected).build());
        return row;
    }

    /**
     * Recursively converts a Jackson {@link JsonNode} to a DynamoDB
     * {@link AttributeValue} following the vector file's rules.
     */
    static AttributeValue toAttributeValue(JsonNode node) {
        if (node.isNull()) {
            return AttributeValue.builder().nul(true).build();
        }
        if (node.isObject()) {
            Map<String, AttributeValue> m = new LinkedHashMap<>();
            node.fields().forEachRemaining(e ->
                    m.put(e.getKey(), toAttributeValue(e.getValue())));
            return AttributeValue.builder().m(m).build();
        }
        if (node.isArray()) {
            List<AttributeValue> list = new ArrayList<>();
            for (JsonNode item : node) {
                list.add(toAttributeValue(item));
            }
            return AttributeValue.builder().l(list).build();
        }
        if (node.isBoolean()) {
            return AttributeValue.builder().bool(node.booleanValue()).build();
        }
        if (node.isNumber()) {
            // Preserve the exact textual representation so the validator sees
            // e.g. "30000.5" rather than "30000" for a fractional period.
            return AttributeValue.builder().n(node.decimalValue().toPlainString()).build();
        }
        // String
        return AttributeValue.builder().s(node.asText()).build();
    }

    static Map<String, AttributeValue> toAttributeMap(JsonNode objectNode) {
        Map<String, AttributeValue> m = new LinkedHashMap<>();
        objectNode.fields().forEachRemaining(e ->
                m.put(e.getKey(), toAttributeValue(e.getValue())));
        return m;
    }

    // ── W2: SEND_ACTIVE_DTCS always refused when feature off, even with empty STRING set ──────

    /**
     * W2: SEND_ACTIVE_DTCS must be refused with FEATURE_INCLUDE_ACTIVE_DTCS when the feature
     * is off, even when stringSignalIds is EMPTY (no DTC_INFO rows in the manifest).
     *
     * <p>MUTANT-CHECK-W2: if the gate were keyed on {@code !stringSignalIds.isEmpty()}, passing
     * an empty set would silently accept-and-drop SEND_ACTIVE_DTCS → this test fails ✓
     */
    @Test
    public void testSendActiveDtcsRefusedWithEmptyStringSignalIds() throws Exception {
        Class<?> agentFeaturesClass;
        try {
            agentFeaturesClass = Class.forName("com.cms.telemetry.AgentFeatures");
        } catch (ClassNotFoundException e) {
            fail("not implemented: com.cms.telemetry.AgentFeatures not found");
            return;
        }
        java.lang.reflect.Method validateMethod;
        try {
            validateMethod = CampaignSchemeValidator.class.getMethod(
                    "validate", Map.class, Set.class, Set.class, Set.class, agentFeaturesClass);
        } catch (NoSuchMethodException e) {
            fail("not implemented: validate(Map,Set,Set,Set,AgentFeatures) not found");
            return;
        }

        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type", AttributeValue.builder().s("TIME_BASED").build());
        cs.put("periodMs", AttributeValue.builder().n("30000").build());
        cs.put("diagnosticsMode", AttributeValue.builder().s("SEND_ACTIVE_DTCS").build());

        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("collectionScheme", AttributeValue.builder().m(cs).build());
        row.put("signalsToCollect", AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().n("1").build())).build());

        // Build AgentFeatures with includeActiveDtcs=false (all s4 features off)
        Object features = agentFeaturesClass.getConstructor(
                boolean.class, boolean.class, boolean.class,
                long.class, long.class, long.class, int.class,
                boolean.class, boolean.class, boolean.class, boolean.class, boolean.class)
                .newInstance(false, false, false,
                             104_857_600L, 524_288_000L, 2_592_000L, 3_000,
                             false, false, false, false, false);

        // Pass EMPTY stringSignalIds — the sentinel that used to suppress the check
        CampaignSchemeValidator.ValidationResult result =
                (CampaignSchemeValidator.ValidationResult) validateMethod.invoke(
                        null, row, MANIFEST_IDS, Collections.emptySet(), CATALOG_IDS, features);

        assertFalse("SEND_ACTIVE_DTCS with feature off must be refused even with empty STRING set",
                result.isOk());
        assertTrue("must get FEATURE_INCLUDE_ACTIVE_DTCS",
                result.errorCodes.contains(CampaignSchemeValidator.FEATURE_INCLUDE_ACTIVE_DTCS));
    }

    // ── VSS 6.1 D9: OBD ID ranges 1000–1255 and 2000–6095 ────────────────────

    /** Both OBD ranges are inclusive; IDs between and around them are not OBD. */
    @Test
    public void testIsObdSignalRanges() {
        for (int id : new int[] {1000, 1255, 2000, 3264, 6095}) {
            assertTrue("signal " + id + " must be OBD", CampaignSchemeValidator.isObdSignal(id));
        }
        for (int id : new int[] {999, 1256, 1300, 1999, 6096}) {
            assertFalse("signal " + id + " must not be OBD", CampaignSchemeValidator.isObdSignal(id));
        }
    }

    /**
     * A signal in the 2000–6095 OBD range (3264) in signalsToCollect is refused with
     * FEATURE_OBD_PIDS when obd_pids is off. Mutant-check: the old 1000–1255-only bound
     * lets it through → this test fails.
     */
    @Test
    public void testObdHighRangeSignalRefusedWithAllOff() {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type",     AttributeValue.builder().s("TIME_BASED").build());
        cs.put("periodMs", AttributeValue.builder().n("30000").build());
        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("collectionScheme", AttributeValue.builder().m(cs).build());
        row.put("signalsToCollect", AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().n("3264").build())).build());

        CampaignSchemeValidator.ValidationResult result =
                CampaignSchemeValidator.validate(row, MANIFEST_IDS, Collections.emptySet(),
                        Collections.emptySet(), AgentFeatures.ALL_OFF);

        assertFalse("OBD signal 3264 with obdPids=false must be refused", result.isOk());
        assertTrue("must get FEATURE_OBD_PIDS",
                result.errorCodes.contains(CampaignSchemeValidator.FEATURE_OBD_PIDS));
    }

    // ── W2: OBD signal refused with ALL_OFF + empty STRING set ───────────────

    /**
     * W2 (P3): An OBD-II PID (signal 1013) in signalsToCollect must be refused with
     * FEATURE_OBD_PIDS when ALL_OFF features are passed and stringSignalIds is EMPTY.
     *
     * <p>Mutant-check: restoring {@code !stringSignalIds.isEmpty()} as a sentinel for the
     * OBD/SOME/IP gate would skip the check when the STRING set is empty → this test fails ✓
     */
    @Test
    public void testObdSignalRefusedWithAllOff_emptyStringSet() {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type",     AttributeValue.builder().s("TIME_BASED").build());
        cs.put("periodMs", AttributeValue.builder().n("30000").build());

        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("collectionScheme", AttributeValue.builder().m(cs).build());
        // signal 1013 is an OBD-II PID (range 1000–1255)
        row.put("signalsToCollect", AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().n("1013").build())).build());

        // ALL_OFF features, EMPTY STRING set — the former sentinel would skip this check
        AgentFeatures features = AgentFeatures.ALL_OFF;
        CampaignSchemeValidator.ValidationResult result =
                CampaignSchemeValidator.validate(row, MANIFEST_IDS, Collections.emptySet(),
                        Collections.emptySet(), features);

        assertFalse("OBD signal 1013 with obdPids=false must be refused even with empty STRING set",
                result.isOk());
        assertTrue("must get FEATURE_OBD_PIDS",
                result.errorCodes.contains(CampaignSchemeValidator.FEATURE_OBD_PIDS));
    }

    // ── Cycle 3 W1: SOME/IP condition signal refused with ALL_OFF + empty STRING set ──

    /**
     * Cycle 3 W1 (probe P5): a SOME/IP signal (1300) used only in the collection condition, not
     * in {@code signalsToCollect}, must be refused with FEATURE_SOMEIP_COLLECTION when the
     * features are ALL_OFF and stringSignalIds is EMPTY. 1300 is deliberately not collected, so
     * only the condition-signal gate (not the collect-list gate) can produce the refusal; the
     * message is checked to name the condition. Control: the same row with someipCollection on
     * gets no FEATURE_SOMEIP_COLLECTION.
     *
     * <p>Mutant-check (cycle 3 M6): wrapping the condition-signal gate's loop in
     * {@code if (!stringSignalIds.isEmpty())} skips it here → this test fails.
     */
    @Test
    public void testSomeipConditionSignalRefusedWithAllOff_emptyStringSet() {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type", AttributeValue.builder().s("CONDITION_BASED").build());
        cs.put("conditionExpression", AttributeValue.builder().s("signal(1300) > 1").build());

        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("collectionScheme", AttributeValue.builder().m(cs).build());
        row.put("signalsToCollect", AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().n("1").build())).build());

        CampaignSchemeValidator.ValidationResult off =
                CampaignSchemeValidator.validate(row, MANIFEST_IDS, Collections.emptySet(),
                        Collections.emptySet(), AgentFeatures.ALL_OFF);
        assertTrue("SOME/IP condition signal 1300 with someipCollection=false must get "
                        + "FEATURE_SOMEIP_COLLECTION even with an empty STRING set: " + off.errorCodes,
                off.errorCodes.contains(CampaignSchemeValidator.FEATURE_SOMEIP_COLLECTION));
        boolean namesCondition = false;
        for (String m : off.errorMessages) {
            if (m.contains("conditionExpression signal 1300")) namesCondition = true;
        }
        assertTrue("the refusal must come from the condition-signal gate: " + off.errorMessages,
                namesCondition);

        AgentFeatures someipOn = new AgentFeatures(
                false, false, false,
                104_857_600L, 524_288_000L, 2_592_000L, AgentFeatures.DEFAULT_SAMPLE_BUFFER_CAP,
                false, true, false, false, false);
        CampaignSchemeValidator.ValidationResult on =
                CampaignSchemeValidator.validate(row, MANIFEST_IDS, Collections.emptySet(),
                        Collections.emptySet(), someipOn);
        assertFalse("control: with someipCollection=true the gate must not fire: " + on.errorCodes,
                on.errorCodes.contains(CampaignSchemeValidator.FEATURE_SOMEIP_COLLECTION));
    }

    // ── W2: DTC_QUERY fetch entry refused with ALL_OFF + empty STRING set ────

    /**
     * W2 (P4): A DTC_QUERY fetch entry must be refused with FEATURE_UDS_DTC_FETCH when
     * ALL_OFF features are passed and stringSignalIds is EMPTY.
     *
     * <p>Mutant-check: restoring {@code !stringSignalIds.isEmpty()} as a sentinel in the
     * fetch-routing condition would let the entry fall through to the backward-compat path
     * instead of the gate → this test fails ✓
     */
    @Test
    public void testFetchEntryRefusedWithAllOff_emptyStringSet() {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type",     AttributeValue.builder().s("TIME_BASED").build());
        cs.put("periodMs", AttributeValue.builder().n("30000").build());

        // A minimal DTC_QUERY fetch entry
        Map<String, AttributeValue> fetchEntry = new LinkedHashMap<>();
        fetchEntry.put("signalId",             AttributeValue.builder().n("1").build());
        fetchEntry.put("functionName",          AttributeValue.builder().s("DTC_QUERY").build());
        fetchEntry.put("executionFrequencyMs",  AttributeValue.builder().n("30000").build());
        fetchEntry.put("params", AttributeValue.builder().l(Arrays.asList(
                AttributeValue.builder().n("-1").build(),
                AttributeValue.builder().n("2").build(),
                AttributeValue.builder().n("-1").build())).build());

        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("collectionScheme",  AttributeValue.builder().m(cs).build());
        row.put("signalsToCollect",  AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().n("1").build())).build());
        row.put("signalsToFetch",    AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().m(fetchEntry).build())).build());

        // ALL_OFF features, EMPTY STRING set — the former sentinel skipped the gate
        AgentFeatures features = AgentFeatures.ALL_OFF;
        CampaignSchemeValidator.ValidationResult result =
                CampaignSchemeValidator.validate(row, MANIFEST_IDS, Collections.emptySet(),
                        Collections.emptySet(), features);

        assertFalse("DTC_QUERY fetch entry with udsDtcFetch=false must be refused even with empty STRING set",
                result.isOk());
        assertTrue("must get FEATURE_UDS_DTC_FETCH",
                result.errorCodes.contains(CampaignSchemeValidator.FEATURE_UDS_DTC_FETCH));
    }

    // ── W2: baseline set accepts live UDS row shape ───────────────────────────

    /**
     * W2 (live UDS): With the CMS baseline (udsDtcFetch=true, all other s4 flags off),
     * a DTC_QUERY fetch entry with a STRING-type signal is accepted.
     */
    @Test
    public void testBaselineAcceptsUdsFetchEntry() {
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type",     AttributeValue.builder().s("TIME_BASED").build());
        cs.put("periodMs", AttributeValue.builder().n("30000").build());

        // Minimal DTC_QUERY fetch entry
        Map<String, AttributeValue> fetchEntry = new LinkedHashMap<>();
        fetchEntry.put("signalId",            AttributeValue.builder().n("901").build());
        fetchEntry.put("functionName",         AttributeValue.builder().s("DTC_QUERY").build());
        fetchEntry.put("executionFrequencyMs", AttributeValue.builder().n("30000").build());
        fetchEntry.put("params", AttributeValue.builder().l(Arrays.asList(
                AttributeValue.builder().n("-1").build(),
                AttributeValue.builder().n("2").build(),
                AttributeValue.builder().n("-1").build())).build());

        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("collectionScheme",  AttributeValue.builder().m(cs).build());
        row.put("signalsToCollect",  AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().n("901").build())).build());
        row.put("signalsToFetch",    AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().m(fetchEntry).build())).build());

        // CMS_BASELINE: udsDtcFetch=true; signal 901 is STRING type
        Set<Integer> stringIds = Collections.singleton(901);
        CampaignSchemeValidator.ValidationResult result =
                CampaignSchemeValidator.validate(row, MANIFEST_IDS, stringIds,
                        Collections.emptySet(), AgentFeatures.CMS_BASELINE);

        assertTrue("live UDS row shape must be accepted with CMS_BASELINE: " + result.errorCodes,
                result.isOk());
    }

    // ── Warning 3: Java 2^32 guard with cap above 4 GiB ──────────────────────

    /**
     * Verifies that 4096 MB (= 2^32 bytes exactly) is refused by the 2^32 rule
     * even when the per-partition cap is above 4 GiB.  Catches mutant JX3 (Java
     * 2^32 size guard removed): without the guard, 4096 MB passes the 5 GiB cap
     * and is accepted instead of refused.
     *
     * <p>Mutant JX3: in CampaignSchemeValidator, removed the {@code sizeBytes >= UINT32_MAX}
     * guard. With the mutant, 4096 MB = 4294967296 &lt; 5 GiB cap → accepted.
     * Without the mutant, 4096 MB = 4294967296 = UINT32_MAX = 2^32 ≥ UINT32_MAX → PARTITION_SIZE ✓
     */
    @Test
    public void testPartitionSizeAboveUint32RefusedWhenCapAllows() {
        // maxPartitionBytes = 5 GiB (above the 2^32 = 4 GiB boundary)
        final long fiveGiB = 5L * 1024 * 1024 * 1024;
        AgentFeatures features = new AgentFeatures(false, false, true, fiveGiB, fiveGiB * 2);

        // Build a row with maximumSize = {MB: 4096} → 4096 * 1_048_576 = 2^32 bytes
        Map<String, AttributeValue> maxSizeMap = new LinkedHashMap<>();
        maxSizeMap.put("unit", AttributeValue.builder().s("MB").build());
        maxSizeMap.put("value", AttributeValue.builder().n("4096").build());

        Map<String, AttributeValue> ttlMap = new LinkedHashMap<>();
        ttlMap.put("unit", AttributeValue.builder().s("DAYS").build());
        ttlMap.put("value", AttributeValue.builder().n("7").build());

        Map<String, AttributeValue> storageOptions = new LinkedHashMap<>();
        storageOptions.put("storageLocation", AttributeValue.builder().s("loc1").build());
        storageOptions.put("maximumSize",     AttributeValue.builder().m(maxSizeMap).build());
        storageOptions.put("minimumTimeToLive", AttributeValue.builder().m(ttlMap).build());

        Map<String, AttributeValue> partition = new LinkedHashMap<>();
        partition.put("id",             AttributeValue.builder().s("default").build());
        partition.put("storageOptions", AttributeValue.builder().m(storageOptions).build());
        partition.put("uploadOptions",  AttributeValue.builder().m(
                Collections.singletonMap("expression",
                        AttributeValue.builder().s("signal(40) < 1").build())).build());

        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type", AttributeValue.builder().s("CONDITION_BASED").build());
        cs.put("conditionExpression", AttributeValue.builder().s("signal(40) > 0.3").build());
        cs.put("dataPartitions", AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().m(partition).build())).build());

        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("collectionScheme", AttributeValue.builder().m(cs).build());
        row.put("signalsToCollect", AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().n("40").build())).build());
        row.put("campaignName", AttributeValue.builder().s("test-campaign").build());

        CampaignSchemeValidator.ValidationResult result =
                CampaignSchemeValidator.validate(row, MANIFEST_IDS, Collections.emptySet(),
                        Collections.emptySet(), features);

        assertFalse("4096 MB = 2^32 bytes must be refused by 2^32 guard", result.isOk());
        assertTrue("Expected PARTITION_SIZE but got: " + result.errorCodes,
                result.errorCodes.contains(CampaignSchemeValidator.PARTITION_SIZE));
    }

    // ── TT.2: direct TTL cap tests ────────────────────────────────────────────

    /**
     * Helper: build a minimal valid store-and-forward row with the given TTL unit/value.
     * Uses a 6-arg AgentFeatures with the supplied cap so the caller can test the cap check.
     */
    private static Map<String, AttributeValue> buildSnfRow(String ttlUnit, int ttlValue) {
        Map<String, AttributeValue> ttlMap = new LinkedHashMap<>();
        ttlMap.put("unit",  AttributeValue.builder().s(ttlUnit).build());
        ttlMap.put("value", AttributeValue.builder().n(String.valueOf(ttlValue)).build());

        Map<String, AttributeValue> maxSizeMap = new LinkedHashMap<>();
        maxSizeMap.put("unit",  AttributeValue.builder().s("MB").build());
        maxSizeMap.put("value", AttributeValue.builder().n("50").build());

        Map<String, AttributeValue> storageOptions = new LinkedHashMap<>();
        storageOptions.put("storageLocation",   AttributeValue.builder().s("default_data").build());
        storageOptions.put("maximumSize",        AttributeValue.builder().m(maxSizeMap).build());
        storageOptions.put("minimumTimeToLive",  AttributeValue.builder().m(ttlMap).build());

        Map<String, AttributeValue> partition = new LinkedHashMap<>();
        partition.put("id",             AttributeValue.builder().s("default").build());
        partition.put("storageOptions", AttributeValue.builder().m(storageOptions).build());
        partition.put("uploadOptions",  AttributeValue.builder().m(
                Collections.singletonMap("expression",
                        AttributeValue.builder().s("signal(40) < 1").build())).build());

        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type",                AttributeValue.builder().s("CONDITION_BASED").build());
        cs.put("conditionExpression", AttributeValue.builder().s("signal(40) > 0.3").build());
        cs.put("dataPartitions",      AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().m(partition).build())).build());

        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("collectionScheme",  AttributeValue.builder().m(cs).build());
        row.put("signalsToCollect",  AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().n("40").build())).build());
        row.put("campaignName",      AttributeValue.builder().s("test-campaign").build());
        return row;
    }

    /**
     * TT.2: cap=3600, 1 HOUR (=3600 s) == cap → accepted.
     * Mutant M2: {@code >} changed to {@code >=} → 1 HOUR refused → test fails.
     */
    @Test
    public void ttlCap3600_oneHour_atCapAccepted() {
        // 1 HOUR = 3600 s == cap → accepted
        AgentFeatures features = new AgentFeatures(false, false, true,
                104_857_600L, 524_288_000L, 3_600L);
        CampaignSchemeValidator.ValidationResult result =
                CampaignSchemeValidator.validate(buildSnfRow("HOURS", 1),
                        MANIFEST_IDS, Collections.emptySet(), Collections.emptySet(), features);
        assertTrue("1 HOUR == cap 3600 s must be accepted; got: " + result.errorCodes,
                result.isOk());
    }

    /**
     * TT.2: cap=3600, 2 HOURS (=7200 s) > cap → PARTITION_TTL.
     * Mutant M1: cap check removed → 7200 s accepted → test fails.
     * Mutant M3: cap hardcoded to 2_592_000 (ignores features) → 7200 s accepted → test fails.
     */
    @Test
    public void ttlCap3600_twoHours_exceedsCap_refused() {
        // 2 HOURS = 7200 s > cap 3600 s → refused
        AgentFeatures features = new AgentFeatures(false, false, true,
                104_857_600L, 524_288_000L, 3_600L);
        CampaignSchemeValidator.ValidationResult result =
                CampaignSchemeValidator.validate(buildSnfRow("HOURS", 2),
                        MANIFEST_IDS, Collections.emptySet(), Collections.emptySet(), features);
        assertFalse("2 HOURS = 7200 s > cap 3600 s must be refused", result.isOk());
        assertTrue("Expected PARTITION_TTL but got: " + result.errorCodes,
                result.errorCodes.contains(CampaignSchemeValidator.PARTITION_TTL));
    }

    /**
     * TT.2: cap=0 → "not configured" error.
     * Mutant M4: {@code cap <= 0} accepted → 1 HOUR passes → test fails.
     */
    @Test
    public void ttlCapZero_anyTtl_refusedNotConfigured() {
        // cap=0 → fail closed: every TTL refused
        AgentFeatures features = new AgentFeatures(false, false, true,
                104_857_600L, 524_288_000L, 0L);
        CampaignSchemeValidator.ValidationResult result =
                CampaignSchemeValidator.validate(buildSnfRow("HOURS", 1),
                        MANIFEST_IDS, Collections.emptySet(), Collections.emptySet(), features);
        assertFalse("cap=0 must refuse every TTL", result.isOk());
        assertTrue("Expected PARTITION_TTL but got: " + result.errorCodes,
                result.errorCodes.contains(CampaignSchemeValidator.PARTITION_TTL));
        // Verify the specific "not configured" message
        assertTrue("Expected 'not configured' in error messages; got: " + result.errorMessages,
                result.errorMessages.stream().anyMatch(
                        msg -> msg.contains("not configured")));
    }

    // ── T8.3: direct maxSampleCount cap tests ─────────────────────────────────

    /**
     * Helper: build a minimal valid TIME_BASED row with one signalOption entry
     * carrying the given maxSampleCount.
     */
    private static Map<String, AttributeValue> buildSignalOptionRow(int maxSampleCount) {
        Map<String, AttributeValue> sigOpt = new LinkedHashMap<>();
        sigOpt.put("maxSampleCount", AttributeValue.builder().n(String.valueOf(maxSampleCount)).build());

        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type", AttributeValue.builder().s("TIME_BASED").build());
        cs.put("periodMs", AttributeValue.builder().n("30000").build());
        cs.put("signalOptions", AttributeValue.builder().m(
                Collections.singletonMap("1", AttributeValue.builder().m(sigOpt).build())).build());

        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("collectionScheme", AttributeValue.builder().m(cs).build());
        row.put("signalsToCollect", AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().n("1").build())).build());
        row.put("campaignName", AttributeValue.builder().s("test-campaign").build());
        return row;
    }

    /**
     * T8.3: cap=5, maxSampleCount=5 (at cap) → accepted.
     * Mutant catch: validator keeps {@code msc > 1} → msc=5 refused → test fails.
     * Mutant catch: validator uses literal 3000 instead of features field → cap ignored,
     *   msc=5 still accepted; but {@code testSampleBufferCap5_exceeds_refused} then catches it.
     */
    @Test
    public void testSampleBufferCap5_cap5Accepted() {
        // 7-arg constructor: sampleBufferCap = 5
        AgentFeatures features = new AgentFeatures(false, false, false,
                104_857_600L, 524_288_000L, 2_592_000L, 5);
        CampaignSchemeValidator.ValidationResult result =
                CampaignSchemeValidator.validate(buildSignalOptionRow(5),
                        MANIFEST_IDS, Collections.emptySet(), Collections.emptySet(), features);
        assertTrue("maxSampleCount=5 with cap=5 must be accepted; errors: " + result.errorCodes,
                result.isOk());
    }

    /**
     * T8.3: cap=5, maxSampleCount=6 (over cap) → SAMPLE_BUFFER_OVER_CAP.
     * Mutant catch: validator uses literal 3000 → 6 < 3000 → accepted → test fails.
     * Mutant catch: cap check removed → 6 accepted → test fails.
     */
    @Test
    public void testSampleBufferCap5_exceeds_refused() {
        // 7-arg constructor: sampleBufferCap = 5
        AgentFeatures features = new AgentFeatures(false, false, false,
                104_857_600L, 524_288_000L, 2_592_000L, 5);
        CampaignSchemeValidator.ValidationResult result =
                CampaignSchemeValidator.validate(buildSignalOptionRow(6),
                        MANIFEST_IDS, Collections.emptySet(), Collections.emptySet(), features);
        assertFalse("maxSampleCount=6 with cap=5 must be refused", result.isOk());
        assertTrue("Expected SAMPLE_BUFFER_OVER_CAP but got: " + result.errorCodes,
                result.errorCodes.contains(CampaignSchemeValidator.SAMPLE_BUFFER_OVER_CAP));
    }
}
