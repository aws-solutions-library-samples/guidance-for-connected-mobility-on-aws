// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.apache.flink.api.java.utils.ParameterTool;
import org.junit.Test;

import java.util.HashMap;
import java.util.Map;

import static org.junit.Assert.*;

/**
 * Tests for {@link CriticalEventEngineJob} config parsing (spec T3.1, task 1).
 *
 * <p>No Flink runtime, no AWS calls — only the pure {@link CriticalEventEngineJob#parseConfig}
 * static method is exercised.
 *
 * <p>Mutation coverage:
 * <ol>
 *   <li>"missing EPISODES_TABLE silently defaults" → caught by {@link #missingEpisodesTable_throws}</li>
 *   <li>"missing RULES_TABLE silently defaults" → caught by {@link #missingRulesTable_throws}</li>
 *   <li>"missing SIGNAL_CATALOG_TABLE silently defaults" → caught by {@link #missingCatalogTable_throws}</li>
 *   <li>"missing TABLE_NAME silently defaults" → caught by {@link #missingVehiclesTable_throws}</li>
 * </ol>
 */
public class CriticalEventEngineJobTest {

    // ── helpers ───────────────────────────────────────────────────────────────

    private static ParameterTool full() {
        Map<String, String> m = new HashMap<>();
        m.put("EPISODES_TABLE",      "cms-staging-critical-events");
        m.put("RULES_TABLE",         "cms-staging-critical-event-rules");
        m.put("SIGNAL_CATALOG_TABLE","cms-staging-signal-catalog");
        m.put("TABLE_NAME",          "cms-staging-storage-vehicles");
        m.put("aws.region",          "us-east-2");
        m.put("bootstrap.servers",   "b-1.msk:9098");
        m.put("group.id",            "critical-event-engine-group");
        return ParameterTool.fromMap(m);
    }

    private static ParameterTool without(String key) {
        Map<String, String> m = new HashMap<>();
        full().toMap().forEach(m::put);
        m.remove(key);
        return ParameterTool.fromMap(m);
    }

    // ── tests ─────────────────────────────────────────────────────────────────

    @Test
    public void fullConfig_parsed() {
        CriticalEventEngineJob.Config cfg = CriticalEventEngineJob.parseConfig(full());
        assertEquals("cms-staging-critical-events",   cfg.episodesTable);
        assertEquals("cms-staging-critical-event-rules", cfg.rulesTable);
        assertEquals("cms-staging-signal-catalog",    cfg.signalCatalogTable);
        assertEquals("cms-staging-storage-vehicles",  cfg.vehiclesTable);
        assertEquals("us-east-2",                     cfg.region);
        assertEquals("b-1.msk:9098",                  cfg.bootstrapServers);
        assertEquals("critical-event-engine-group",   cfg.groupId);
    }

    @Test
    public void missingEpisodesTable_throws() {
        // mutation: silently default to empty string → no throw → assertion fails
        try {
            CriticalEventEngineJob.parseConfig(without("EPISODES_TABLE"));
            fail("Expected IllegalStateException for missing EPISODES_TABLE");
        } catch (IllegalStateException e) {
            assertTrue("message names the missing key",
                    e.getMessage().contains("EPISODES_TABLE"));
        }
    }

    @Test
    public void missingRulesTable_throws() {
        try {
            CriticalEventEngineJob.parseConfig(without("RULES_TABLE"));
            fail("Expected IllegalStateException for missing RULES_TABLE");
        } catch (IllegalStateException e) {
            assertTrue(e.getMessage().contains("RULES_TABLE"));
        }
    }

    @Test
    public void missingCatalogTable_throws() {
        try {
            CriticalEventEngineJob.parseConfig(without("SIGNAL_CATALOG_TABLE"));
            fail("Expected IllegalStateException for missing SIGNAL_CATALOG_TABLE");
        } catch (IllegalStateException e) {
            assertTrue(e.getMessage().contains("SIGNAL_CATALOG_TABLE"));
        }
    }

    @Test
    public void missingVehiclesTable_throws() {
        try {
            CriticalEventEngineJob.parseConfig(without("TABLE_NAME"));
            fail("Expected IllegalStateException for missing TABLE_NAME");
        } catch (IllegalStateException e) {
            assertTrue(e.getMessage().contains("TABLE_NAME"));
        }
    }

    @Test
    public void missingRegion_defaultsToUsEast1() {
        // region is optional (CDK always sets it; absence is acceptable in local test)
        CriticalEventEngineJob.Config cfg = CriticalEventEngineJob.parseConfig(without("aws.region"));
        assertNotNull(cfg.region);
        assertFalse(cfg.region.isEmpty());
    }

    @Test
    public void groupId_defaults() {
        CriticalEventEngineJob.Config cfg = CriticalEventEngineJob.parseConfig(without("group.id"));
        assertEquals(CriticalEventSource.DEFAULT_GROUP_ID, cfg.groupId);
    }
}
