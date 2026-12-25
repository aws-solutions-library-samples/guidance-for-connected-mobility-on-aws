package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.*;
import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.io.File;
import java.lang.reflect.Field;
import java.util.*;

import static org.junit.Assert.*;

/**
 * VSS 6.1 spec D10 in the campaign-sync validator (prompt 263): a campaign row that still lists
 * a retired signal ID collects the canonical signal when the car's manifest decodes the canonical
 * and not the retired ID. Before this, the retired ID was undecodable and silently left out of the
 * car's scheme.
 */
public class CampaignSchemeValidatorRetiredTest {

    /** A post-VSS manifest: decodes canonicals 196 (tire FL), 139, 66; not retired 67 or 7. */
    private static final Set<Integer> POST_VSS = Set.of(66, 196, 139);

    private static Map<String, AttributeValue> row(Integer... signals) {
        Map<String, AttributeValue> row = new HashMap<>();
        row.put("campaignId",   AttributeValue.fromS("c-retired"));
        row.put("campaignName", AttributeValue.fromS("cms-live-vehicle-signals"));
        row.put("status",       AttributeValue.fromS("RUNNING"));
        row.put("targetArn",    AttributeValue.fromS("vehicle:VIN"));
        row.put("collectionScheme", AttributeValue.fromM(Map.of(
                "type",     AttributeValue.fromS("TIME_BASED"),
                "periodMs", AttributeValue.fromN("30000"))));
        List<AttributeValue> sigs = new ArrayList<>();
        for (int s : signals) sigs.add(AttributeValue.fromN(String.valueOf(s)));
        row.put("signalsToCollect", AttributeValue.fromL(sigs));
        return row;
    }

    private static CampaignSchemeValidator.ValidationResult validate(
            Map<String, AttributeValue> row, Set<Integer> manifest) {
        return CampaignSchemeValidator.validate(row, manifest, Collections.emptySet(),
                AgentFeatures.CMS_BASELINE);
    }

    @Test
    public void map_isTheDeploymentConfigCopy() throws Exception {
        JsonNode cfg = new ObjectMapper().readTree(
                new File("../../deployment/config/vss/retired-ids-6.1.json")).path("retired");
        Map<Integer, Integer> expected = new HashMap<>();
        cfg.fields().forEachRemaining(e ->
                expected.put(Integer.parseInt(e.getKey()), Integer.parseInt(e.getValue().asText())));
        assertEquals(68, expected.size());
        assertEquals(expected, RetiredSignalIds.MAP);
        assertEquals(196, RetiredSignalIds.canonical(67));
        assertEquals(66, RetiredSignalIds.canonical(66));
    }

    @Test
    public void retiredId_convertedToCanonical_notUndecodable() {
        CampaignSchemeValidator.ValidationResult vr = validate(row(66, 67, 7), POST_VSS);
        assertTrue(vr.errorCodes.toString(), vr.isOk());
        assertEquals(List.of(66, 196, 139), vr.normalizedSignals);
        assertEquals(List.of(), vr.undecodableSignals);
        assertEquals(Map.of(7, 139, 67, 196), vr.convertedSignals());
        assertEquals(List.of(), vr.duplicateSignals);
    }

    @Test
    public void retiredNextToItsCanonical_mergedOnce_notADuplicate() {
        // The 293-signal templates list both 67 and 196, and 7, 27 and 138 (all -> 139).
        CampaignSchemeValidator.ValidationResult vr = validate(row(67, 196, 7, 27, 139), POST_VSS);
        assertEquals(List.of(196, 139), vr.normalizedSignals);
        assertEquals(List.of(), vr.duplicateSignals);
        assertEquals(Map.of(7, 139, 27, 139, 67, 196), vr.convertedSignals());
    }

    @Test
    public void sameRetiredIdTwice_isADuplicateAsWritten() {
        CampaignSchemeValidator.ValidationResult vr = validate(row(67, 67), POST_VSS);
        assertEquals(List.of(196), vr.normalizedSignals);
        assertEquals(List.of(67), vr.duplicateSignals);
    }

    @Test
    public void preVssManifest_decodesRetiredId_keepsItAsWritten() {
        // After a per-model pointer rollback the car's manifest decodes 67 again (and may also
        // decode 196): the row's ID stays as written.
        CampaignSchemeValidator.ValidationResult vr = validate(row(66, 67), Set.of(66, 67, 196));
        assertEquals(List.of(66, 67), vr.normalizedSignals);
        assertEquals(Map.of(), vr.convertedSignals());
    }

    @Test
    public void canonicalNotDecodable_keepsRetiredIdAsUndecodable() {
        CampaignSchemeValidator.ValidationResult vr = validate(row(66, 67), Set.of(66));
        assertEquals(List.of(66, 67), vr.normalizedSignals);
        assertEquals(List.of(67), vr.undecodableSignals);
        assertEquals(Map.of(), vr.convertedSignals());
    }

    @Test
    public void onlyRetiredIds_stillSent_viaCanonicals() {
        // Without the conversion every ID is undecodable -> NO_DECODABLE_SIGNALS (NOT_SENT).
        CampaignSchemeValidator.ValidationResult vr = validate(row(67, 7), POST_VSS);
        assertTrue(vr.errorCodes.toString(), vr.isOk());
        assertEquals(List.of(196, 139), vr.normalizedSignals);
    }

    // ── review p263 c1 W1: IDs named by signalOptions / signalsToFetch stay as written ──

    @Test
    public void retiredIdWithSignalOption_keptAsWritten_rowStillSent() {
        Map<String, AttributeValue> r = row(66, 67);
        Map<String, AttributeValue> cs = new HashMap<>(r.get("collectionScheme").m());
        cs.put("signalOptions", AttributeValue.fromM(Map.of("67", AttributeValue.fromM(
                Map.of("maxSampleCount", AttributeValue.fromN("5"))))));
        r.put("collectionScheme", AttributeValue.fromM(cs));
        CampaignSchemeValidator.ValidationResult vr = validate(r, POST_VSS);
        assertTrue(vr.errorCodes.toString(), vr.isOk());   // was SIGNAL_OPTION_NOT_COLLECTED
        assertEquals(List.of(66, 67), vr.normalizedSignals);
        assertEquals(List.of(67), vr.undecodableSignals);
        assertEquals(Map.of(), vr.convertedSignals());
    }

    @Test
    public void idsNamedOutsideCollect_readsOptionsAndFetch() {
        Map<String, AttributeValue> cs = Map.of("signalOptions", AttributeValue.fromM(Map.of(
                "67", AttributeValue.fromM(Map.of()), "x", AttributeValue.fromM(Map.of()))));
        AttributeValue fetch = AttributeValue.fromL(List.of(
                AttributeValue.fromM(Map.of("signalId", AttributeValue.fromN("7"))),
                AttributeValue.fromS("junk")));
        assertEquals(Set.of(67, 7), CampaignSchemeValidator.idsNamedOutsideCollect(cs, fetch));
    }

    // ── end to end through planForCar: the car's scheme carries the canonical ──

    @Test
    public void planForCar_schemeCarriesCanonicalIds() throws Exception {
        String syncId = "meridian-azimuth-v1@7c32a325e704";
        DecoderManifest.Builder dm = DecoderManifest.newBuilder().setSyncId(syncId);
        for (int id : POST_VSS) dm.addCanSignals(CANSignal.newBuilder().setSignalId(id).build());
        CampaignSyncProcessor.ManifestInfo m = new CampaignSyncProcessor.ManifestInfo(
                dm.build().toByteArray(), syncId, SyncIds.baseName(syncId), POST_VSS);

        CampaignSyncProcessor.CampaignSyncSink sink = new CampaignSyncProcessor.CampaignSyncSink(
                "test-campaigns", "test-bucket", "us-east-2", "", "");
        set(sink, "manifestDelivered", new HashSet<String>());
        set(sink, "vinToVehicleId",    new HashMap<String, String>());
        set(sink, "lastCheckin",       new HashMap<String, Long>());
        set(sink, "syncedVehicles",    new HashSet<String>());
        set(sink, "allCampaignsCache", new ArrayList<>());

        CampaignSyncProcessor.CarSyncPlan plan =
                sink.planForCar("VIN", List.of(row(66, 67, 196, 7)), m);
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan.outcomes.get(0);
        assertNull(out.notSentReason);
        List<Integer> ids = new ArrayList<>();
        for (SignalInformation si : out.scheme.getSignalInformationList()) ids.add(si.getSignalId());
        assertEquals(List.of(66, 196, 139), ids);

        // Same scheme (and sync ID) as a row written with the canonicals.
        CampaignSyncProcessor.CarSyncPlan canonical =
                sink.planForCar("VIN", List.of(row(66, 196, 139)), m);
        assertEquals(canonical.outcomes.get(0).syncId, out.syncId);
    }

    private static void set(Object target, String field, Object value) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField(field);
        f.setAccessible(true);
        f.set(target, value);
    }

    /**
     * Prompt 311: the held-signal check reads signalsToCollect as written AND after conversion, but no retired
     * ID maps to or from a held signal today, so the as-written half (CampaignSchemeValidator.addHeldSignalErrors
     * rawCollected) can't be exercised here (mutant java-M5 is equivalent). If this fails, add a held case that
     * goes through convertRetired.
     */
    @Test
    public void noRetiredIdMapsToOrFromAHeldSignal() {
        for (java.util.Map.Entry<Integer, Integer> e : RetiredSignalIds.MAP.entrySet()) {
            org.junit.Assert.assertFalse("retired " + e.getKey() + " is held",
                    CampaignSchemeValidator.HELD_SIGNALS.containsKey(e.getKey()));
            org.junit.Assert.assertFalse("retired " + e.getKey() + " converts to held " + e.getValue(),
                    CampaignSchemeValidator.HELD_SIGNALS.containsKey(e.getValue()));
        }
        org.junit.Assert.assertFalse(RetiredSignalIds.MAP.isEmpty());
    }
}
