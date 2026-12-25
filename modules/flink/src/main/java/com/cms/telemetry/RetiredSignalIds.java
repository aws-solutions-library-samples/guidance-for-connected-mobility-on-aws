package com.cms.telemetry;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.io.InputStream;
import java.util.Collections;
import java.util.HashMap;
import java.util.Iterator;
import java.util.Map;

/**
 * VSS 6.1 spec D10: retired signal ID → canonical signal ID, loaded once from the classpath
 * resource {@code /vss/retired-ids-6.1.json} (a copy of {@code deployment/config/vss/retired-ids-6.1.json},
 * pinned by {@code test_vss_bundled_copies.py}). Retired IDs are never reused, so mapping one to
 * its canonical is always safe.
 *
 * <p>Used by {@link CampaignSchemeValidator} so a campaign row that still lists a retired ID
 * collects the canonical signal instead of silently dropping it as undecodable (prompt 263).
 * On a load failure the map is empty and an ERROR is logged;
 * {@code CampaignSchemeValidatorRetiredTest.map_isTheDeploymentConfigCopy} pins the map to the
 * deployment config copy so a broken resource fails the build, not the car.
 */
public final class RetiredSignalIds {

    private static final Logger LOG = LoggerFactory.getLogger(RetiredSignalIds.class);

    static final String RESOURCE = "/vss/retired-ids-6.1.json";

    /** Unmodifiable retired → canonical map; empty only when the resource failed to load. */
    public static final Map<Integer, Integer> MAP = load();

    private RetiredSignalIds() {}

    /** The canonical ID for {@code id} when it is retired, else {@code id} itself. */
    public static int canonical(int id) {
        Integer c = MAP.get(id);
        return c != null ? c : id;
    }

    static Map<Integer, Integer> load() {
        Map<Integer, Integer> m = new HashMap<>();
        try (InputStream is = RetiredSignalIds.class.getResourceAsStream(RESOURCE)) {
            if (is == null) {
                LOG.error("{} not found on classpath; retired-ID conversion disabled", RESOURCE);
                return Collections.emptyMap();
            }
            JsonNode retired = new ObjectMapper().readTree(is).path("retired");
            Iterator<Map.Entry<String, JsonNode>> it = retired.fields();
            while (it.hasNext()) {
                Map.Entry<String, JsonNode> e = it.next();
                int from = Integer.parseInt(e.getKey());
                int to = Integer.parseInt(e.getValue().asText());
                if (from <= 0 || to <= 0 || from == to) {
                    throw new IllegalStateException("bad retired-ID entry " + from + " -> " + to);
                }
                m.put(from, to);
            }
            for (Integer to : m.values()) {
                if (m.containsKey(to)) {
                    throw new IllegalStateException("canonical " + to + " is itself retired");
                }
            }
        } catch (Exception ex) {
            LOG.error("Failed to load {}: {}; retired-ID conversion disabled", RESOURCE,
                    CampaignSchemeValidator.sanitize(ex.getMessage() != null ? ex.getMessage() : ""));
            return Collections.emptyMap();
        }
        return Collections.unmodifiableMap(m);
    }
}
