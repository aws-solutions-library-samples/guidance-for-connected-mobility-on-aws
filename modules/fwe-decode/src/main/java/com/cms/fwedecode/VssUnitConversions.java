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
import java.util.Iterator;
import java.util.List;
import java.util.Map;
import java.util.function.IntUnaryOperator;

/**
 * VSS 6.1 value conversions for samples decoded with a snapshot that predates the switch (spec
 * 2026-12-07-vss-6-1-signal-alignment D11 "In readers", T3.10 U2a). Shared by {@code FWTelemetryProcessor} and the
 * lake writer so both readers emit one unit per signal ID.
 *
 * <p>Loaded from the classpath resource {@link #RESOURCE}, a byte-equal copy of
 * {@code deployment/config/vss/conversions-6.1.json} (checked by
 * {@code deployment/scripts/tests/test_vss_bundled_copies.py}); it ships in both readers' jars with fwe-decode.
 * Each entry is {@code x → factor·x + offset} for one canonical signal ID.
 *
 * <p><strong>A bad or missing file refuses to load</strong> ({@link IllegalStateException} at class init, so the
 * job fails to start): unlike the retired-ID map, an identity fallback here would silently store old-unit values
 * beside new-unit ones under one ID.
 *
 * <p>Order (D10, review T1.5 S7): a retired ID is converted with its canonical's entry, so callers pass their
 * retired-ID → canonical map; the sample keeps its wire ID and name (the reader's own remap re-IDs it).
 */
public final class VssUnitConversions {

    private static final Logger LOG = LoggerFactory.getLogger(VssUnitConversions.class);

    public static final String RESOURCE = "/vss/conversions-6.1.json";

    /** The bundled conversions; loading fails closed. */
    public static final VssUnitConversions BUNDLED = fromClasspath();

    private final Map<Integer, double[]> byId;

    private VssUnitConversions(Map<Integer, double[]> byId) {
        this.byId = Collections.unmodifiableMap(byId);
    }

    private static VssUnitConversions fromClasspath() {
        InputStream is = VssUnitConversions.class.getResourceAsStream(RESOURCE);
        if (is == null) throw new IllegalStateException(RESOURCE + " not found on classpath");
        return load(is);
    }

    /**
     * Parses {@code {"<id>": {"from_unit", "to_unit", "factor", "offset", ...}, ...}}. Refuses (throws
     * {@link IllegalStateException}) an empty file, a non-integer or non-positive ID, a missing or empty unit, a
     * factor that is missing, non-numeric, non-finite or zero, and an offset that is missing, non-numeric or
     * non-finite.
     */
    public static VssUnitConversions load(InputStream is) {
        JsonNode root;
        try (InputStream in = is) {
            root = new ObjectMapper().readTree(in);
        } catch (IOException e) {
            throw new IllegalStateException("cannot read " + RESOURCE + ": " + e.getClass().getSimpleName(), e);
        }
        if (root == null || !root.isObject() || root.size() == 0) {
            throw new IllegalStateException(RESOURCE + ": not a non-empty object");
        }
        Map<Integer, double[]> m = new HashMap<>();
        Iterator<Map.Entry<String, JsonNode>> it = root.fields();
        while (it.hasNext()) {
            Map.Entry<String, JsonNode> e = it.next();
            int id;
            try {
                id = Integer.parseInt(e.getKey());
            } catch (NumberFormatException ex) {
                throw new IllegalStateException(RESOURCE + ": bad signal ID '" + e.getKey() + "'");
            }
            JsonNode v = e.getValue();
            String where = RESOURCE + " entry " + e.getKey();
            if (id <= 0 || !v.isObject()) throw new IllegalStateException(where + ": bad entry");
            for (String unit : new String[] {"from_unit", "to_unit"}) {
                if (!v.path(unit).isTextual() || v.path(unit).asText().isEmpty()) {
                    throw new IllegalStateException(where + ": missing " + unit);
                }
            }
            JsonNode f = v.get("factor");
            JsonNode o = v.get("offset");
            if (f == null || !f.isNumber() || !Double.isFinite(f.asDouble()) || f.asDouble() == 0.0) {
                throw new IllegalStateException(where + ": bad factor");
            }
            if (o == null || !o.isNumber() || !Double.isFinite(o.asDouble())) {
                throw new IllegalStateException(where + ": bad offset");
            }
            m.put(id, new double[] {f.asDouble(), o.asDouble()});
        }
        return new VssUnitConversions(m);
    }

    /** IDs with a conversion entry. */
    public java.util.Set<Integer> ids() {
        return byId.keySet();
    }

    /** {@code factor·x + offset} for {@code canonicalId}'s entry; {@code x} when it has none. */
    public double apply(int canonicalId, double x) {
        double[] fo = byId.get(canonicalId);
        return fo == null ? x : fo[0] * x + fo[1];
    }

    /**
     * Returns {@code samples} in VSS 6.1 units for a snapshot whose units are {@code units}
     * ({@link SignalNameResolver#vssUnits}). A sample is <em>convertible</em> when it is numeric, not complex-typed,
     * and its canonical ID ({@code canonicalOf.applyAsInt(signalId)}, D10) has an entry; every other sample passes
     * through. Order, IDs and names are kept.
     * <ul>
     *   <li>{@code NEW}: the list itself is returned.</li>
     *   <li>{@code OLD}: each convertible sample gets {@code factor·x + offset}.</li>
     *   <li>{@code UNKNOWN} (review R1, R2): the units can't be told, so each convertible sample is <strong>dropped</strong>
     *       (its value would be wrong under one of the two answers) and a WARN names the sync ID and the count. The
     *       other samples are kept.</li>
     * </ul>
     *
     * @param decoderSyncId the upload's decoder sync ID, for the WARN only
     */
    public List<Sample> toVssUnits(List<Sample> samples, SignalNameResolver.VssUnits units,
                                   IntUnaryOperator canonicalOf, String decoderSyncId) {
        // MUTANT target (new snapshot converted too): dropping this early return.
        if (units == SignalNameResolver.VssUnits.NEW) return samples;
        // MUTANT target (UNKNOWN treated as OLD): drop = false converts unknown-unit values.
        boolean drop = units != SignalNameResolver.VssUnits.OLD;   // UNKNOWN, and null fails closed too
        List<Sample> out = null;
        int dropped = 0;
        for (int i = 0; i < samples.size(); i++) {
            Sample s = samples.get(i);
            double[] fo = null;
            if (!(s.isString() || s.complexType || s.doubleValue == null || s.signalId <= 0)) {
                // MUTANT target (conversion before remap): looking up s.signalId instead of its canonical.
                fo = byId.get(canonicalOf.applyAsInt(s.signalId));
            }
            if (fo == null) {
                if (out != null) out.add(s);
                continue;
            }
            if (out == null) out = new ArrayList<>(samples.subList(0, i));
            if (drop) {
                dropped++;
            } else {
                out.add(new Sample(s.vehicleId, s.signalName, s.signalId, s.sampleTimeMs,
                        fo[0] * s.doubleValue + fo[1], s.decoderSyncId, s.campaignSyncId, s.complexType));
            }
        }
        if (dropped > 0) {
            LOG.warn("Snapshot units unknown for '{}': dropped {} sample(s) of converted IDs, kept the rest",
                    LogSanitizer.sanitize(String.valueOf(decoderSyncId)), dropped);
        }
        return out == null ? samples : out;
    }
}
