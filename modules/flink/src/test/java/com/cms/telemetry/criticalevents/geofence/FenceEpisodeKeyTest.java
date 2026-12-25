// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import com.cms.telemetry.criticalevents.Episode;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.nio.charset.StandardCharsets;
import java.util.Map;

import static org.junit.Assert.*;

/**
 * Episode identity per fence (spec D4 "Episode identity per fence"; T2.2 → T3.2/T3.6). Fence subject
 * {@code <event_id>@<geofenceId>}; episode SK {@code EP#<subject>#<openedAtCarMs>}; marker SK {@code OPEN#<subject>};
 * explicit {@code eventId} / {@code geofenceId} attributes on every new fence episode and marker. GOLDEN: non-fence
 * keys are byte-identical to stage 2a's {@link Episode} builders (literals below were printed by 2a's
 * {@code Episode.episodeKey} / {@code markerKey} / {@code coverageKey} on 2026-12-12).
 */
public class FenceEpisodeKeyTest {

    private static final long MS = 1765000000123L;

    // ── fence keys ──────────────────────────────────────────────────────────

    @Test
    public void subjectIsEventIdAtGeofenceId() {
        assertEquals("critical_event.geofence_enter@gf-n01", FenceKeys.subject("critical_event.geofence_enter", "gf-n01"));
        assertEquals("critical_event.geofence_dwell@gf-a-2", FenceKeys.subject("critical_event.geofence_dwell", "gf-a-2"));
    }

    @Test
    public void episodeKeyCarriesSubjectThenCarTime() {
        assertEquals("EP#critical_event.geofence_enter@gf-n01#1765000000123",
                FenceKeys.episodeKey("critical_event.geofence_enter", "gf-n01", MS));
    }

    @Test
    public void markerKeyCarriesSubject() {
        assertEquals("OPEN#critical_event.geofence_enter@gf-n01", FenceKeys.markerKey("critical_event.geofence_enter", "gf-n01"));
    }

    @Test
    public void fenceKeysAgreeWithEpisodeBuildersOnTheSubject() {
        assertEquals(Episode.episodeKey("critical_event.geofence_exit@gf-n01", MS), FenceKeys.episodeKey("critical_event.geofence_exit", "gf-n01", MS));
        assertEquals(Episode.markerKey("critical_event.geofence_exit@gf-n01"), FenceKeys.markerKey("critical_event.geofence_exit", "gf-n01"));
    }

    @Test
    public void existingParserRsplitStillFindsTheSubject() {
        String key = FenceKeys.episodeKey("critical_event.geofence_speed", "gf-n01", MS);
        assertEquals("EP#critical_event.geofence_speed@gf-n01", key.substring(0, key.lastIndexOf('#')));
        assertEquals("1765000000123", key.substring(key.lastIndexOf('#') + 1));
    }

    @Test
    public void subjectParsesBackToEventIdAndGeofenceId() {
        assertEquals("critical_event.geofence_enter", FenceKeys.eventIdOf("critical_event.geofence_enter@gf-n01"));
        assertEquals("gf-n01", FenceKeys.geofenceIdOf("critical_event.geofence_enter@gf-n01"));
    }

    @Test
    public void nonFenceSubjectParsesToItselfWithNoGeofence() {
        assertEquals("critical_event.stranded", FenceKeys.eventIdOf("critical_event.stranded"));
        assertNull(FenceKeys.geofenceIdOf("critical_event.stranded"));
    }

    @Test
    public void fenceItemAttributesNameEventAndGeofence() {
        Map<String, AttributeValue> a = FenceKeys.attributes("critical_event.geofence_enter@gf-n01");
        assertEquals(2, a.size());
        assertEquals("critical_event.geofence_enter", a.get("eventId").s());
        assertEquals("gf-n01", a.get("geofenceId").s());
    }

    @Test
    public void nonFenceItemAttributesHaveNoGeofenceId() {
        Map<String, AttributeValue> a = FenceKeys.attributes("critical_event.oil_pressure_lost");
        assertFalse(a.containsKey("geofenceId"));
    }

    // ── GOLDEN: non-fence keys byte-for-byte ─────────────────────────────────

    private static void assertBytes(String expected, String actual) {
        assertArrayEquals(expected, expected.getBytes(StandardCharsets.UTF_8), actual.getBytes(StandardCharsets.UTF_8));
    }

    @Test
    public void goldenOilPressureLost() {
        assertBytes("EP#critical_event.oil_pressure_lost#1765000000123",
                Episode.episodeKey("critical_event.oil_pressure_lost", MS));
        assertBytes("EP#critical_event.oil_pressure_lost#1765000000123",
                FenceKeys.episodeKey("critical_event.oil_pressure_lost", null, MS));
        assertBytes("OPEN#critical_event.oil_pressure_lost", Episode.markerKey("critical_event.oil_pressure_lost"));
        assertBytes("OPEN#critical_event.oil_pressure_lost",
                FenceKeys.markerKey("critical_event.oil_pressure_lost", null));
        assertBytes("COV#critical_event.oil_pressure_lost", Episode.coverageKey("critical_event.oil_pressure_lost"));
    }

    @Test
    public void goldenStranded() {
        assertBytes("EP#critical_event.stranded#1765000000123", Episode.episodeKey("critical_event.stranded", MS));
        assertBytes("EP#critical_event.stranded#1765000000123",
                FenceKeys.episodeKey("critical_event.stranded", null, MS));
        assertBytes("OPEN#critical_event.stranded", Episode.markerKey("critical_event.stranded"));
        assertBytes("OPEN#critical_event.stranded", FenceKeys.markerKey("critical_event.stranded", null));
        assertBytes("COV#critical_event.stranded", Episode.coverageKey("critical_event.stranded"));
    }

    @Test
    public void goldenEngineOverheatFast() {
        assertBytes("EP#critical_event.engine_overheat_fast#1765000000123",
                Episode.episodeKey("critical_event.engine_overheat_fast", MS));
        assertBytes("EP#critical_event.engine_overheat_fast#1765000000123",
                FenceKeys.episodeKey("critical_event.engine_overheat_fast", null, MS));
        assertBytes("OPEN#critical_event.engine_overheat_fast", Episode.markerKey("critical_event.engine_overheat_fast"));
        assertBytes("COV#critical_event.engine_overheat_fast",
                Episode.coverageKey("critical_event.engine_overheat_fast"));
    }

    @Test
    public void goldenDead12vParked() {
        assertBytes("EP#critical_event.dead_12v_parked#1765000000123",
                Episode.episodeKey("critical_event.dead_12v_parked", MS));
        assertBytes("OPEN#critical_event.dead_12v_parked", Episode.markerKey("critical_event.dead_12v_parked"));
        assertBytes("OPEN#critical_event.dead_12v_parked", FenceKeys.markerKey("critical_event.dead_12v_parked", null));
        assertBytes("COV#critical_event.dead_12v_parked", Episode.coverageKey("critical_event.dead_12v_parked"));
    }
}
