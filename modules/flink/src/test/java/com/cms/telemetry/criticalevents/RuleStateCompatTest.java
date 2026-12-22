// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.ObjectMapper;
import org.apache.flink.api.common.ExecutionConfig;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.api.java.typeutils.runtime.kryo.KryoSerializer;
import org.apache.flink.core.memory.DataInputDeserializer;
import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.junit.Test;

import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.Base64;
import java.util.List;

import static org.junit.Assert.*;

/**
 * Snapshot compatibility of {@code rule-state} (review g1-3 cycle 1 Critical, decision 20). {@link
 * CriticalEventEngine.RuleState} is {@code Types.GENERIC} (Kryo FieldSerializer, untagged fields), so stage 2 must read
 * bytes written by stage 1's class. The fixture {@code critical-events/rule-state-stage1.kryo.b64} was written once by
 * stage 1's {@code RuleState} ({@code origin/main} at the time of the fix) with
 * {@code new KryoSerializer<>(RuleState.class, new ExecutionConfig())}; the values asserted below are the ones the
 * generator set. Also: hold progress (kept in its own {@code hold-state}) survives a snapshot/restore.
 */
public class RuleStateCompatTest {

    private static final ObjectMapper MAPPER = new ObjectMapper();

    private static byte[] stage1Bytes() throws Exception {
        try (InputStream in = RuleStateCompatTest.class.getResourceAsStream(
                "/critical-events/rule-state-stage1.kryo.b64")) {
            assertNotNull("fixture missing", in);
            return Base64.getDecoder().decode(new String(in.readAllBytes(), StandardCharsets.US_ASCII).trim());
        }
    }

    @Test
    public void stage1RuleStateBytes_readWithCurrentClass() throws Exception {
        KryoSerializer<CriticalEventEngine.RuleState> ser =
                new KryoSerializer<>(CriticalEventEngine.RuleState.class, new ExecutionConfig());
        CriticalEventEngine.RuleState rs = ser.deserialize(new DataInputDeserializer(stage1Bytes()));

        assertTrue(rs.hasOpenEpisode);
        assertEquals("oil_pressure_lost#1000", rs.episodeKey);
        assertTrue(rs.notified);
        assertEquals(99_000L, rs.expiresAtMs);
        assertEquals("default", rs.episodeForm);
        assertEquals(1_000L, rs.openedAtCarMs);
        assertEquals(2, rs.episodeRuleVersion);
        assertEquals("default", rs.selectedForm);
        assertEquals("fuel", rs.hysteresisCandidate);
        assertEquals(1, rs.hysteresisWindowCount);
        assertEquals(7L, rs.lastWindowBoundary);
        assertEquals(5_000L, rs.clearHoldStartCarMs);
        assertEquals("default", rs.clearFormInUse);
        assertEquals(3, rs.ruleVersion);
        assertNotNull(rs.coverageTracker);
        assertEquals(1, rs.formSignals.size());
        CarSignals cs = rs.formSignals.get("default");
        assertNotNull(cs);
        assertEquals(700.0, cs.latest(56), 0.0);
        assertEquals(2, cs.readingCount(56));
        assertEquals(2_000L, cs.lastSeenCarMs(56));
    }

    /** The engine's own descriptor type is the same Kryo serializer the fixture was written with. */
    @Test
    public void ruleStateDescriptorIsKryoGeneric() {
        assertTrue(Types.GENERIC(CriticalEventEngine.RuleState.class).createSerializer(new ExecutionConfig())
                instanceof KryoSerializer);
    }

    // ── hold progress across snapshot/restore ──────────────────────────────────

    private static final String EVT = "critical_event.compat_hold_fixture";
    private static final String V = "V-COMPAT";
    private static final long T0 = 1_700_000_000_000L;
    private static final long LAG = 500L;

    private static List<EventRule> holdRules() throws Exception {
        String json = "{\"event_id\":\"" + EVT + "\",\"kind\":\"event\",\"rule_version\":1,"
                + "\"alert_code\":\"EVT_TIRE_FAST_LEAK\",\"severity_hint\":\"P0\",\"rule_type\":\"hold\","
                + "\"hold_ms\":5000,\"enabled\":true,"
                + "\"any_of\":[{\"label\":\"FL\",\"condition\":\"signal(196) < 20\"}],"
                + "\"clear\":{\"condition\":\"signal(196) >= 28\",\"hold_ms\":120000,\"max_open_ms\":86400000},"
                + "\"inputs\":[{\"signal_id\":196,\"unit\":\"PSI\",\"max_interval_ms\":30000,"
                + "\"valid_min\":1,\"valid_max\":80}]}";
        return EngineHarness.rules(List.of(MAPPER.readTree(json)));
    }

    private static KeyedOneInputStreamOperatorTestHarness<String, String, String> operator(String id)
            throws Exception {
        CriticalEventEngine engine = new CriticalEventEngine(FixedRuleSource.ref(id), InMemoryEpisodeStore.factory(id),
                (PowertrainLookup.Source) v -> null, null);
        return new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(engine),
                CriticalEventEngine.VEHICLE_ID, Types.STRING);
    }

    private static void feed(KeyedOneInputStreamOperatorTestHarness<String, String, String> h, long offsetMs,
                             double fl) throws Exception {
        long pt = T0 + offsetMs + LAG;
        h.setStateTtlProcessingTime(pt);
        h.setProcessingTime(pt);
        h.processElement(EngineHarness.tires(V, T0 + offsetMs, fl, 30, 30, 30).json(), pt);
    }

    /** Runs 30 PSI warm-up and two TRUE readings (30 s, 34 s: 4 s held), then snapshots. */
    private static OperatorSubtaskState holdInProgressSnapshot(String id, InMemoryEpisodeStore store)
            throws Exception {
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h = operator(id);
        h.open();
        try {
            feed(h, 0, 30);
            feed(h, 10_000, 30);
            feed(h, 20_000, 30);
            feed(h, 30_000, 15);
            feed(h, 34_000, 15);
            assertTrue("opened before hold_ms", store.episodes(V, EVT).isEmpty());
            return h.snapshot(1L, T0 + 34_000 + LAG);
        } finally {
            h.close();
        }
    }

    @Test
    public void holdProgress_survivesSnapshotRestore() throws Exception {
        String id = "rule-state-compat-restore";
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        FixedRuleSource.set(id, TestCatalog.catalog(), holdRules());
        OperatorSubtaskState snap = holdInProgressSnapshot(id, store);

        KeyedOneInputStreamOperatorTestHarness<String, String, String> h2 = operator(id);
        h2.initializeState(snap);
        h2.open();
        try {
            feed(h2, 35_000, 15); // 5 s held since 30 s: completes only if progress was restored
            assertEquals("hold progress lost across restore", 1, store.episodes(V, EVT).size());
            assertEquals(T0 + 35_000, store.episodes(V, EVT).get(0).opened.openedAtCarMs);
        } finally {
            h2.close();
        }
    }

    /** Control: the same reading on an operator started without the snapshot does not open (hold restarts). */
    @Test
    public void holdProgress_withoutRestore_restarts() throws Exception {
        String id = "rule-state-compat-norestore";
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        FixedRuleSource.set(id, TestCatalog.catalog(), holdRules());
        holdInProgressSnapshot(id, store);

        KeyedOneInputStreamOperatorTestHarness<String, String, String> h2 = operator(id);
        h2.open();
        try {
            feed(h2, 35_000, 15);
            assertTrue("opened without restored hold progress", store.episodes(V, EVT).isEmpty());
        } finally {
            h2.close();
        }
    }
}
