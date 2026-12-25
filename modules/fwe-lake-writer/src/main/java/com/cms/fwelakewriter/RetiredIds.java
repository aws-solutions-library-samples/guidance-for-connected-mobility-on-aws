package com.cms.fwelakewriter;

import com.cms.fwedecode.Sample;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.io.InputStream;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/**
 * Retired signal ID → canonical ID (spec 2026-12-07-vss-6-1-signal-alignment D10, "Samples still carrying a
 * retired ID").
 *
 * <p>Loaded once from the classpath resource {@code /vss/retired-ids-6.1.json}, a byte-equal copy of
 * {@code deployment/config/vss/retired-ids-6.1.json} (checked by
 * {@code deployment/scripts/tests/test_vss_bundled_copies.py}). Cars on an old decoder manifest keep uploading
 * a retired ID for up to 31 days; the lake writer maps it to the canonical ID before routing and row building,
 * so the row's {@code signal_id} is the canonical ID and its {@code signal_name} the canonical's name.
 *
 * <p><strong>Gated by the {@code retired.ids.remap} app property</strong> (default false; review g3d2 W1): the
 * writer doesn't read the signal catalog, so the mapping stays off, and the writer's output equals today's, until
 * the restart after VSS 6.1 D7 step 3 turns it on ({@link SampleRows}, {@code FweSampleLakeWriter.nameResolver}).
 *
 * <p><strong>Load failure → identity map, logged at ERROR</strong>, the same fallback as
 * {@code FWTelemetryProcessor.RETIRED_TO_CANONICAL} (which logs WARN). Failing closed would stop the job and hold
 * every car's samples in Kafka for a file whose absence only affects the retired IDs; with the identity map those
 * samples are still stored, under their retired ID, which is what the writer did before this mapping. The file's
 * presence is a build property, so {@code RetiredIdsTest} pins that the bundled resource loads all its entries.
 */
final class RetiredIds {

    private static final Logger LOG = LoggerFactory.getLogger(RetiredIds.class);

    static final String RESOURCE = "/vss/retired-ids-6.1.json";

    /** Retired ID → canonical ID; empty when the resource failed to load. */
    static final Map<Integer, Integer> RETIRED_TO_CANONICAL = load(RetiredIds.class.getResourceAsStream(RESOURCE));

    private RetiredIds() {}

    /**
     * Parses {@code {"retired": {"<retired>": "<canonical>", ...}}}. Never throws: a null stream or a bad file
     * yields an empty (identity) map and an ERROR log.
     */
    static Map<Integer, Integer> load(InputStream is) {
        Map<Integer, Integer> m = new HashMap<>();
        if (is == null) {
            LOG.error("{} not found on classpath; retired-ID remap disabled (samples keep their wire ID)", RESOURCE);
            return Collections.emptyMap();
        }
        try (InputStream in = is) {
            JsonNode retired = new ObjectMapper().readTree(in).path("retired");
            if (!retired.isObject() || retired.size() == 0) {
                throw new IllegalArgumentException("no \"retired\" object");
            }
            retired.fields().forEachRemaining(e ->
                    m.put(Integer.parseInt(e.getKey()), Integer.parseInt(e.getValue().asText())));
        } catch (Exception ex) {
            LOG.error("Failed to load {}: {}; retired-ID remap disabled (samples keep their wire ID)",
                    RESOURCE, ex.getClass().getSimpleName());
            return Collections.emptyMap();
        }
        LOG.info("Retired-ID map loaded: {} entries", m.size());
        return Collections.unmodifiableMap(m);
    }

    /** The canonical ID for {@code id}; {@code id} itself when it is not retired. */
    static int canonical(int id) {
        return RETIRED_TO_CANONICAL.getOrDefault(id, id);
    }

    /**
     * Canonical ID → the retired ID whose DBC signal the new decoder seed decodes for it ({@code decoder_from} in
     * {@code deployment/config/vss/cleanup-6.1.json}, pinned by {@code RetiredIdsTest}). Every other canonical's
     * kept signal is its own.
     */
    static final Map<Integer, Integer> DECODER_FROM = Map.of(243, 61, 257, 50);

    /** Tie-break rank of {@code wireId} among the wire IDs of {@code canonical}: lower is kept. */
    static int wireRank(int wireId, int canonical) {
        // Mutation M-RETIRED-WRONG (canonical ranked above decoder_from): RetiredIdsTest's 61/243 case FAILs.
        if (wireId == DECODER_FROM.getOrDefault(canonical, canonical)) return 0;
        if (wireId == canonical) return 1;
        return 2;
    }

    /**
     * Remaps every sample of one upload (spec D10) and keeps one sample per canonical ID and sample time (review
     * g3d2 W1): when the upload carries more than one wire ID for a canonical at one sample time (an old manifest
     * decodes the retired and the canonical DBC signals separately), the sample whose wire ID the new decoder seed
     * decodes is kept ({@link #DECODER_FROM}, else the canonical's own, else the first in wire order) and the others
     * are dropped. Complex-typed samples pass through unchanged. Order is preserved.
     */
    static List<Sample> remapUpload(List<Sample> wire) {
        Map<String, Integer> keptWire = new HashMap<>();
        for (Sample s : wire) {
            if (s.complexType) continue;
            int c = canonical(s.signalId);
            String key = key(c, s.sampleTimeMs);
            Integer kept = keptWire.get(key);
            if (kept == null || wireRank(s.signalId, c) < wireRank(kept, c)) {
                keptWire.put(key, s.signalId);
            }
        }
        List<Sample> out = new ArrayList<>(wire.size());
        for (Sample s : wire) {
            if (s.complexType) {
                out.add(s);
                continue;
            }
            int c = canonical(s.signalId);
            if (keptWire.get(key(c, s.sampleTimeMs)) == s.signalId) {
                out.add(remap(s));
            }
        }
        return out;
    }

    private static String key(int canonical, long sampleTimeMs) {
        return canonical + ":" + sampleTimeMs;
    }

    /**
     * Returns {@code sample} with a retired ID replaced by its canonical ID, or {@code sample} itself when its ID
     * is not retired. The name is the one the decoder resolved (the canonical's name when the manifest has it, see
     * {@link RetiredIdNameResolver}); a {@code "signal_<retired>"} fallback name becomes {@code "signal_<canonical>"}.
     */
    static Sample remap(Sample sample) {
        int canonical = canonical(sample.signalId);
        if (canonical == sample.signalId) {
            return sample;
        }
        String name = ("signal_" + sample.signalId).equals(sample.signalName)
                ? "signal_" + canonical : sample.signalName;
        return sample.isString()
                ? new Sample(sample.vehicleId, name, canonical, sample.sampleTimeMs, sample.stringValue,
                        sample.decoderSyncId, sample.campaignSyncId, sample.complexType)
                : new Sample(sample.vehicleId, name, canonical, sample.sampleTimeMs, sample.doubleValue,
                        sample.decoderSyncId, sample.campaignSyncId, sample.complexType);
    }

    /**
     * Returns {@code names} with each retired ID given its canonical's name when the manifest has the canonical,
     * so a retired-ID sample gets the canonical name. Entries with no canonical in {@code names} are kept.
     * Returns {@code names} itself when nothing changes.
     */
    static Map<Integer, String> canonicalNames(Map<Integer, String> names) {
        Map<Integer, String> out = null;
        for (Map.Entry<Integer, Integer> e : RETIRED_TO_CANONICAL.entrySet()) {
            String canonicalName = names.get(e.getValue());
            if (canonicalName != null && !canonicalName.equals(names.get(e.getKey()))) {
                if (out == null) out = new HashMap<>(names);
                out.put(e.getKey(), canonicalName);
            }
        }
        return out == null ? names : Collections.unmodifiableMap(out);
    }
}
