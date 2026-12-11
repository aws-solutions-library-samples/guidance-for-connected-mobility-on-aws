package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.*;
import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.io.InputStream;
import java.lang.reflect.Field;
import java.util.*;

import static org.junit.Assert.*;

/**
 * Red-phase per-car routing tests driven by {@code campaign_model_routing_vectors.json}.
 *
 * <p>Calls {@link CampaignSyncProcessor.CampaignSyncSink#planForCar} with a per-car
 * {@link CampaignSyncProcessor.ManifestInfo} built from the vector's {@code car} entry.
 * All tests FAIL on assertion against the current stub (which still uses MANIFEST_MISMATCH
 * instead of the new per-model routing rules).
 */
public class CampaignSyncProcessorPerCarTest {

    private static final ObjectMapper MAPPER = new ObjectMapper();
    private static final String VIN = "TEST-VIN-PERCAR-001";

    // ─────────────────────────────────────────────────────────────────────────
    // Helpers
    // ─────────────────────────────────────────────────────────────────────────

    static class NoopDdb implements DynamoDbClient {
        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    private static CampaignSyncProcessor.CampaignSyncSink buildSink() throws Exception {
        CampaignSyncProcessor.CampaignSyncSink sink =
                new CampaignSyncProcessor.CampaignSyncSink(
                        "test-campaigns", "test-bucket", "us-east-2", "", "");
        set(sink, "ddb",               new NoopDdb());
        set(sink, "manifestInfoCache", new HashMap<String, CampaignSyncProcessor.ManifestInfo>());
        set(sink, "manifestDelivered", new HashSet<String>());
        set(sink, "vinToVehicleId",    new HashMap<String, String>());
        set(sink, "lastCheckin",        new HashMap<String, Long>());
        set(sink, "syncedVehicles",     new HashSet<String>());
        set(sink, "allCampaignsCache",  new ArrayList<>());
        set(sink, "campaignsCacheTime", 0L);
        set(sink, "cacheTime",          System.currentTimeMillis());
        set(sink, "lastStaleCheck",     System.currentTimeMillis());
        return sink;
    }

    private static void set(Object target, String field, Object value) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField(field);
        f.setAccessible(true);
        f.set(target, value);
    }

    /** Builds ManifestInfo for a named car key from the routing vector file's manifests map. */
    private static CampaignSyncProcessor.ManifestInfo manifestForCar(JsonNode manifests, String carKey) {
        JsonNode m = manifests.get(carKey);
        assertNotNull("unknown car key: " + carKey, m);
        String syncId   = m.get("syncId").asText();
        String baseName = m.get("baseName").asText();
        Set<Integer> sigIds = new HashSet<>();
        for (JsonNode id : m.get("signalIds")) sigIds.add(id.asInt());

        // Build real bytes so CampaignSchemeValidator can run validation
        DecoderManifest.Builder dm = DecoderManifest.newBuilder().setSyncId(syncId);
        for (int id : sigIds) dm.addCanSignals(CANSignal.newBuilder().setSignalId(id).build());
        byte[] bytes = dm.build().toByteArray();
        return new CampaignSyncProcessor.ManifestInfo(bytes, syncId, baseName,
                Collections.unmodifiableSet(sigIds));
    }

    /**
     * Recursively converts a Jackson JsonNode to a DynamoDB AttributeValue.
     * Handles: text → S, integer → N, number → N, array → L, object → M, null/missing → omit.
     */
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

    /**
     * Builds the DDB row from vector fields: row fields + content fields
     * + status=RUNNING, targetArn=vehicle:{vin}, campaignId.
     */
    private static Map<String, AttributeValue> buildRow(JsonNode vec, String campaignId) {
        Map<String, AttributeValue> row = new LinkedHashMap<>();
        // Required fields
        row.put("campaignId",   AttributeValue.fromS(campaignId));
        row.put("campaignName", AttributeValue.fromS(vec.get("row").get("campaignName").asText()));
        row.put("status",       AttributeValue.fromS("RUNNING"));
        row.put("targetArn",    AttributeValue.fromS("vehicle:" + VIN));

        // row-level optional fields (decoderManifestId, restrictToDecoderManifest, etc.)
        vec.get("row").fields().forEachRemaining(e -> {
            if (!"campaignName".equals(e.getKey())) {
                row.put(e.getKey(), jsonToAv(e.getValue()));
            }
        });

        // content fields (collectionScheme, signalsToCollect, signalsToFetch, etc.)
        vec.get("content").fields().forEachRemaining(e -> row.put(e.getKey(), jsonToAv(e.getValue())));

        return row;
    }

    private static JsonNode loadVectors() throws Exception {
        InputStream is = CampaignSyncProcessorPerCarTest.class.getResourceAsStream(
                "/campaign_model_routing_vectors.json");
        assertNotNull("campaign_model_routing_vectors.json must be on the test classpath", is);
        return MAPPER.readTree(is);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 1. All routing vectors — one assertion block per vector in a named loop
    //    All FAIL against the stub (MANIFEST_MISMATCH instead of new routing).
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void allRoutingVectors_matchExpectedOutcome() throws Exception {
        JsonNode root    = loadVectors();
        JsonNode manifests = root.get("manifests");
        JsonNode vectors = root.get("vectors");

        List<String> failures = new ArrayList<>();
        int idx = 0;

        for (JsonNode vec : vectors) {
            String name      = vec.get("name").asText();
            String campaignId = "cmp-" + idx;
            JsonNode exp     = vec.get("expect");
            boolean expectSent = exp.get("sent").asBoolean();

            Map<String, AttributeValue> row = buildRow(vec, campaignId);
            CampaignSyncProcessor.ManifestInfo m = manifestForCar(manifests, vec.get("car").asText());

            CampaignSyncProcessor.CampaignSyncSink sink;
            try {
                sink = buildSink();
            } catch (Exception e) {
                failures.add("[" + name + "]: could not build sink: " + e);
                idx++;
                continue;
            }

            CampaignSyncProcessor.CarSyncPlan plan = sink.planForCar(VIN,
                    Collections.singletonList(row), m);
            assertEquals("plan must have one outcome for vector [" + name + "]",
                    1, plan.outcomes.size());
            CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan.outcomes.get(0);

            try {
                if (expectSent) {
                    assertNull("row must be sent for vector [" + name + "]; got notSentReason="
                            + out.notSentReason, out.notSentReason);

                    // Check undecodable signals list
                    if (exp.has("undecodableSignals")) {
                        List<Integer> expUnd = new ArrayList<>();
                        for (JsonNode id : exp.get("undecodableSignals")) expUnd.add(id.asInt());
                        assertEquals("undecodableSignals mismatch for vector [" + name + "]",
                                expUnd, out.undecodableSignals);

                        // "sent unchanged": undecodable signals must still appear in the scheme's
                        // signal_information list (a mutant that strips them must fail this)
                        if (!expUnd.isEmpty() && out.scheme != null) {
                            Set<Integer> schemeSignalIds = new HashSet<>();
                            for (com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.SignalInformation si
                                    : out.scheme.getSignalInformationList()) {
                                schemeSignalIds.add((int) si.getSignalId());
                            }
                            for (int sigId : expUnd) {
                                assertTrue("scheme must still list undecodable signal " + sigId
                                                + " (sent unchanged) for vector [" + name + "]",
                                        schemeSignalIds.contains(sigId));
                            }
                        }
                    }

                    // Check that the built scheme names the car's manifest syncId
                    if (exp.has("schemeManifestSyncId")) {
                        String expSyncId = exp.get("schemeManifestSyncId").asText();
                        CollectionSchemes cs = CollectionSchemes.parseFrom(plan.schemesBytes);
                        assertTrue("schemesBytes must contain at least one scheme for vector ["
                                + name + "]", cs.getCollectionSchemesCount() > 0);
                        CollectionScheme scheme = cs.getCollectionSchemes(0);
                        assertEquals("scheme.decoderManifestSyncId mismatch for vector [" + name + "]",
                                expSyncId, scheme.getDecoderManifestSyncId());
                    }
                } else {
                    assertNotNull("row must NOT be sent for vector [" + name + "]",
                            out.notSentReason);
                    if (exp.has("javaReason")) {
                        assertEquals("notSentReason mismatch for vector [" + name + "]",
                                exp.get("javaReason").asText(), out.notSentReason);
                    } else if (exp.has("javaReasonPrefix")) {
                        String prefix = exp.get("javaReasonPrefix").asText();
                        assertTrue("notSentReason must start with [" + prefix + "] for vector ["
                                        + name + "]; got: " + out.notSentReason,
                                out.notSentReason.startsWith(prefix));
                    } else {
                        fail("not-sent vector [" + name
                                + "] has neither javaReason nor javaReasonPrefix in expect");
                    }
                }
            } catch (AssertionError ae) {
                failures.add("[" + name + "]: " + ae.getMessage());
            }
            idx++;
        }

        if (!failures.isEmpty()) {
            fail(failures.size() + " vector(s) failed:\n" + String.join("\n", failures));
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 2. All vectors in the file ran
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void allVectorsRan_count() throws Exception {
        JsonNode root = loadVectors();
        int count = root.get("vectors").size();
        assertEquals("routing vector file must have exactly 22 vectors", 22, count);
    }
}
