package com.cms.fwedecode;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.io.IOException;
import java.io.InputStream;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.Iterator;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;
import java.util.function.IntUnaryOperator;

/**
 * VSS 6.1 value maps for the {@code VALUE_MAP} rows (spec 2026-12-07-vss-6-1-signal-alignment D2, D11, T3.10 U3):
 * the car keeps sending the CMS integer (140's 0/1/2, 181's fan steps, 189/192/194's heat levels, 271's 0/1) and the
 * readers map it on <strong>every</strong> upload, whatever the snapshot's units: U1 ({@code 2e87808c4}) converts
 * only the {@code conversions-6.1.json} rows' decoders, so no snapshot's decoder emits these IDs' VSS values (a CAN
 * decoder can't emit a string, and the numeric maps round). Shared by {@code FWTelemetryProcessor} and the lake
 * writer.
 *
 * <p>Loaded from the classpath resource {@link #RESOURCE}, a byte-equal copy of
 * {@code deployment/config/vss/value-maps-6.1.json} (checked by
 * {@code deployment/scripts/tests/test_vss_bundled_copies.py}); it ships in both readers' jars with fwe-decode.
 * A bad or missing file refuses to load ({@link IllegalStateException} at class init): an identity fallback would
 * store raw integers under VSS string or percent signals.
 */
public final class VssValueMaps {

    private static final Logger LOG = LoggerFactory.getLogger(VssValueMaps.class);

    public static final String RESOURCE = "/vss/value-maps-6.1.json";

    /** The bundled maps; loading fails closed. */
    public static final VssValueMaps BUNDLED = fromClasspath();

    /** canonical ID → (CMS integer → VSS value: a {@link String} or a {@link Double}). */
    private final Map<Integer, Map<Long, Object>> byId;
    /** canonical ID → its VSS string values (only IDs whose map yields strings). */
    private final Map<Integer, Set<String>> stringValues;

    private VssValueMaps(Map<Integer, Map<Long, Object>> byId, Map<Integer, Set<String>> stringValues) {
        this.byId = Collections.unmodifiableMap(byId);
        this.stringValues = Collections.unmodifiableMap(stringValues);
    }

    private static VssValueMaps fromClasspath() {
        InputStream is = VssValueMaps.class.getResourceAsStream(RESOURCE);
        if (is == null) throw new IllegalStateException(RESOURCE + " not found on classpath");
        return load(is);
    }

    /**
     * Parses {@code {"about": ..., "<id>": {"vss_path", "kind": "map", "map": {"<int>": <value>, ...}}, ...}}.
     * Refuses (throws {@link IllegalStateException}) an empty file, a non-integer or non-positive ID, a kind other
     * than {@code "map"}, an empty map, a non-integer key, and values that aren't all non-empty strings or all
     * finite numbers.
     */
    public static VssValueMaps load(InputStream is) {
        JsonNode root;
        try (InputStream in = is) {
            root = new ObjectMapper().readTree(in);
        } catch (IOException e) {
            throw new IllegalStateException("cannot read " + RESOURCE + ": " + e.getClass().getSimpleName(), e);
        }
        if (root == null || !root.isObject()) throw new IllegalStateException(RESOURCE + ": not an object");
        Map<Integer, Map<Long, Object>> m = new HashMap<>();
        Map<Integer, Set<String>> strings = new HashMap<>();
        Iterator<Map.Entry<String, JsonNode>> it = root.fields();
        while (it.hasNext()) {
            Map.Entry<String, JsonNode> e = it.next();
            if ("about".equals(e.getKey())) continue;
            String where = RESOURCE + " entry " + e.getKey();
            int id;
            try {
                id = Integer.parseInt(e.getKey());
            } catch (NumberFormatException ex) {
                throw new IllegalStateException(RESOURCE + ": bad signal ID '" + e.getKey() + "'");
            }
            JsonNode v = e.getValue();
            if (id <= 0 || !v.isObject() || !"map".equals(v.path("kind").asText(null))) {
                throw new IllegalStateException(where + ": bad entry");
            }
            JsonNode map = v.get("map");
            if (map == null || !map.isObject() || map.size() == 0) throw new IllegalStateException(where + ": no map");
            Map<Long, Object> values = new HashMap<>();
            Set<String> strs = new HashSet<>();
            int numbers = 0;
            Iterator<Map.Entry<String, JsonNode>> mit = map.fields();
            while (mit.hasNext()) {
                Map.Entry<String, JsonNode> me = mit.next();
                long raw;
                try {
                    raw = Long.parseLong(me.getKey());
                } catch (NumberFormatException ex) {
                    throw new IllegalStateException(where + ": bad CMS value '" + me.getKey() + "'");
                }
                JsonNode t = me.getValue();
                if (t.isTextual() && !t.asText().isEmpty()) {
                    values.put(raw, t.asText());
                    strs.add(t.asText());
                } else if (t.isNumber() && Double.isFinite(t.asDouble())) {
                    values.put(raw, t.asDouble());
                    numbers++;
                } else {
                    throw new IllegalStateException(where + ": bad VSS value for " + me.getKey());
                }
            }
            if (numbers > 0 && !strs.isEmpty()) throw new IllegalStateException(where + ": mixed string and number");
            m.put(id, values);
            if (!strs.isEmpty()) strings.put(id, Collections.unmodifiableSet(strs));
        }
        if (m.isEmpty()) throw new IllegalStateException(RESOURCE + ": no entries");
        return new VssValueMaps(m, strings);
    }

    /** IDs with a value map. */
    public Set<Integer> ids() {
        return byId.keySet();
    }

    /** {@code true} when {@code canonicalId}'s map yields VSS strings (140, 271). */
    public boolean mapsToString(int canonicalId) {
        return stringValues.containsKey(canonicalId);
    }

    /** The VSS value ({@link String} or {@link Double}) of CMS integer {@code raw}, or {@code null} if unmapped. */
    public Object map(int canonicalId, long raw) {
        Map<Long, Object> values = byId.get(canonicalId);
        return values == null ? null : values.get(raw);
    }

    /**
     * Returns {@code samples} with each value-map ID's sample (canonical ID {@code canonicalOf.applyAsInt(signalId)},
     * D10: a retired ID uses its canonical's map) carrying its VSS value: a whole-number CMS value with a map entry
     * becomes the mapped string sample or number sample. A sample whose value has <strong>no entry</strong> (out of
     * range, fractional, non-finite) is dropped with a WARN naming the sync ID, the IDs and the count: a raw integer
     * is never stored under a VSS string or percent signal. A string sample already holding one of the ID's VSS
     * strings passes through; any other string sample of a map ID is dropped. Complex-typed samples and IDs without
     * a map pass through. Order, IDs and names are kept. Independent of the snapshot's units (class doc).
     *
     * @param decoderSyncId the upload's decoder sync ID, for the WARN only
     */
    public List<Sample> toVssValues(List<Sample> samples, IntUnaryOperator canonicalOf, String decoderSyncId) {
        List<Sample> out = null;
        int dropped = 0;
        Set<Integer> droppedIds = null;
        for (int i = 0; i < samples.size(); i++) {
            Sample s = samples.get(i);
            int canonical = s.complexType || s.signalId <= 0 ? -1 : canonicalOf.applyAsInt(s.signalId);
            Map<Long, Object> values = canonical > 0 ? byId.get(canonical) : null;
            if (values == null) {
                if (out != null) out.add(s);
                continue;
            }
            Sample mapped = null;
            if (s.isString()) {
                Set<String> ok = stringValues.get(canonical);
                if (ok != null && ok.contains(s.stringValue)) mapped = s;
            } else if (s.doubleValue != null) {
                double x = s.doubleValue;
                // MUTANT target (unmapped raw value passed through): mapped = s when there is no entry.
                Object t = Double.isFinite(x) && x == Math.rint(x) && Math.abs(x) < 1e15 ? values.get((long) x) : null;
                if (t instanceof String) {
                    mapped = new Sample(s.vehicleId, s.signalName, s.signalId, s.sampleTimeMs, (String) t,
                            s.decoderSyncId, s.campaignSyncId, s.complexType);
                } else if (t instanceof Double) {
                    mapped = new Sample(s.vehicleId, s.signalName, s.signalId, s.sampleTimeMs, (double) (Double) t,
                            s.decoderSyncId, s.campaignSyncId, s.complexType);
                }
            }
            if (out == null) out = new ArrayList<>(samples.subList(0, i));
            if (mapped != null) {
                out.add(mapped);
            } else {
                dropped++;
                if (droppedIds == null) droppedIds = new TreeSet<>();
                droppedIds.add(s.signalId);
            }
        }
        if (dropped > 0) {
            LOG.warn("Value-map IDs {} in '{}': dropped {} sample(s) whose CMS value has no VSS 6.1 map entry",
                    droppedIds, LogSanitizer.sanitize(String.valueOf(decoderSyncId)), dropped);
        }
        return out == null ? samples : out;
    }
}
