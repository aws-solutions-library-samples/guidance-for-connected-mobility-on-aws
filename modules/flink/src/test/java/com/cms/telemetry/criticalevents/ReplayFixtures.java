// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Iterator;
import java.util.List;
import java.util.zip.GZIPInputStream;

/**
 * T1.3c test helper: load replay fixture profiles from
 * {@code src/test/resources/critical-events/replay/<profile>.jsonl} (or {@code .jsonl.gz})
 * and their {@code .manifest.json}.
 */
public final class ReplayFixtures {

    private static final ObjectMapper MAPPER = new ObjectMapper();
    private static final String BASE = "/critical-events/replay/";

    private ReplayFixtures() {}

    /** All profile names present in the replay directory (derived by scanning the manifest files). */
    public static List<String> profiles() {
        // Enumerate by looking for well-known manifests on the classpath; we list by trying known names.
        // The fixture directory listing is not available at runtime, so we scan for *.manifest.json
        // by reading the FIELDS.md companion to get the list, or just probe from a resource listing.
        // Simpler: scan the classpath resource directory via getResourceAsStream on the dir itself.
        List<String> names = new ArrayList<>();
        // We know the resource base; use class loader to list via reading directory manifest trick.
        // Fall back to explicit probing: try all reasonable names.
        // The reliable approach: list via the class's own ClassLoader reading the directory.
        try {
            // Read directory listing via URL
            java.net.URL url = ReplayFixtures.class.getResource(BASE);
            if (url != null) {
                java.io.File dir = new java.io.File(url.toURI());
                if (dir.isDirectory()) {
                    for (java.io.File f : dir.listFiles()) {
                        String n = f.getName();
                        if (n.endsWith(".manifest.json")) {
                            names.add(n.substring(0, n.length() - ".manifest.json".length()));
                        }
                    }
                    names.sort(null);
                    return names;
                }
            }
        } catch (Exception ignored) {}
        // Classpath jar fallback: enumerate by known pattern
        for (String candidate : knownProfiles()) {
            if (ReplayFixtures.class.getResource(BASE + candidate + ".manifest.json") != null) {
                names.add(candidate);
            }
        }
        return names;
    }

    private static List<String> knownProfiles() {
        List<String> p = new ArrayList<>();
        // T1.4 profiles still present (tire_slow_leak, tire_blowout only; engine_overheat
        // and normal_00..19 were replaced by T3.5 four-variant profiles below).
        p.add("tire_blowout"); p.add("tire_slow_leak");
        // T3.5 scenario profiles (four variants each)
        for (String base : new String[]{"engine_overheat", "tire_fast_leak", "tire_gradual_leak", "tire_overheat"}) {
            for (String v : new String[]{"fwe", "fwe_no_wt", "mqtt", "mqtt_no_wt"}) {
                p.add(base + "_" + v);
            }
        }
        // T3.5 normal drives (four variants each)
        for (int i = 0; i < 20; i++) {
            String base = String.format("normal_%02d", i);
            for (String v : new String[]{"fwe", "fwe_no_wt", "mqtt", "mqtt_no_wt"}) {
                p.add(base + "_" + v);
            }
        }
        return p;
    }

    /** The manifest JSON node for the given profile. */
    public static JsonNode manifest(String profile) throws Exception {
        try (InputStream in = open(profile + ".manifest.json")) {
            return MAPPER.readTree(in);
        }
    }

    /** All records for the given profile as JSON nodes, in file order. */
    public static List<JsonNode> records(String profile) throws Exception {
        // Try .jsonl first, then .jsonl.gz
        InputStream raw = ReplayFixtures.class.getResourceAsStream(BASE + profile + ".jsonl");
        InputStream in;
        if (raw != null) {
            in = raw;
        } else {
            InputStream gz = ReplayFixtures.class.getResourceAsStream(BASE + profile + ".jsonl.gz");
            if (gz == null) throw new IllegalArgumentException("no replay fixture for profile: " + profile);
            in = new GZIPInputStream(gz);
        }
        List<JsonNode> out = new ArrayList<>();
        try (BufferedReader br = new BufferedReader(new InputStreamReader(in, StandardCharsets.UTF_8))) {
            String line;
            while ((line = br.readLine()) != null) {
                line = line.trim();
                if (!line.isEmpty()) out.add(MAPPER.readTree(line));
            }
        }
        return out;
    }

    private static InputStream open(String name) {
        InputStream in = ReplayFixtures.class.getResourceAsStream(BASE + name);
        if (in == null) throw new IllegalArgumentException("replay fixture not found: " + name);
        return in;
    }

    // ── Staging fixtures ─────────────────────────────────────────────────────

    private static final String STAGING_BASE = "/critical-events/replay-staging/";

    /** All staging profile names (staging_NN_fwe). */
    public static List<String> stagingProfiles() {
        List<String> names = new ArrayList<>();
        try {
            java.net.URL url = ReplayFixtures.class.getResource(STAGING_BASE);
            if (url != null) {
                java.io.File dir = new java.io.File(url.toURI());
                if (dir.isDirectory()) {
                    for (java.io.File f : dir.listFiles()) {
                        String n = f.getName();
                        if (n.endsWith(".manifest.json")) {
                            names.add(n.substring(0, n.length() - ".manifest.json".length()));
                        }
                    }
                    names.sort(null);
                    return names;
                }
            }
        } catch (Exception ignored) {}
        // fallback: probe known names
        for (int i = 0; i < 50; i++) {
            String cand = String.format("staging_%02d_fwe", i);
            if (ReplayFixtures.class.getResource(STAGING_BASE + cand + ".manifest.json") != null) {
                names.add(cand);
            }
        }
        return names;
    }

    /** Manifest for a staging profile. */
    public static JsonNode stagingManifest(String profile) throws Exception {
        try (InputStream in = openStaging(profile + ".manifest.json")) {
            return MAPPER.readTree(in);
        }
    }

    /** All records for a staging profile; stubs (no input fields) are included. */
    public static List<JsonNode> stagingRecords(String profile) throws Exception {
        InputStream gz = ReplayFixtures.class.getResourceAsStream(STAGING_BASE + profile + ".jsonl.gz");
        if (gz == null) throw new IllegalArgumentException("no staging fixture for profile: " + profile);
        List<JsonNode> out = new ArrayList<>();
        try (BufferedReader br = new BufferedReader(
                new InputStreamReader(new GZIPInputStream(gz), StandardCharsets.UTF_8))) {
            String line;
            while ((line = br.readLine()) != null) {
                line = line.trim();
                if (!line.isEmpty()) out.add(MAPPER.readTree(line));
            }
        }
        return out;
    }

    private static InputStream openStaging(String name) {
        InputStream in = ReplayFixtures.class.getResourceAsStream(STAGING_BASE + name);
        if (in == null) throw new IllegalArgumentException("staging fixture not found: " + name);
        return in;
    }
}
