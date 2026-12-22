// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;

/**
 * Test fake of {@link EpisodeStore} with the same conditions as spec D5 / {@code DynamoEpisodeStore} (architect-owned
 * shared fixture; tests must not loosen these conditions). Instances live in a static registry so the serializable
 * {@link #factory} hands the operator the same instance the test inspects, also across a "restart" (a new harness).
 */
public final class InMemoryEpisodeStore implements EpisodeStore {

    private static final Map<String, InMemoryEpisodeStore> REGISTRY = new ConcurrentHashMap<>();

    /** Stored episode with its mutable lifecycle fields. */
    public static final class Stored {
        public final Episode opened;
        public boolean notified;
        public Long notifiedAtMs;
        public Episode.Status status = Episode.Status.OPEN;
        public Long closedAtCarMs;
        public Long closedAtMs;

        Stored(Episode e) {
            this.opened = e;
            this.notified = e.notified;
            this.notifiedAtMs = e.notifiedAtMs;
        }
    }

    private static final class MarkerRow {
        String episodeKey;
        Episode.Status status;
        boolean notified;
        long expiresAtMs;
        String form;
        long openedAtCarMs;
        int ruleVersion;
    }

    /** vehicleId → eventId → marker. */
    private final Map<String, Map<String, MarkerRow>> markers = new HashMap<>();
    /** episodeKey (with vehicle) → episode, in write order. */
    private final Map<String, Stored> episodes = new LinkedHashMap<>();
    private final List<CoverageItem> coverageWrites = new ArrayList<>();
    private final List<UnconfirmedCarTrigger> unconfirmedCarTriggers = new ArrayList<>();
    /** Operation name → calls. */
    public final Map<String, Integer> calls = new HashMap<>();
    /** Operation name → failures still to throw. */
    private final Map<String, Integer> failNext = new HashMap<>();
    /** Operation name → unchecked failures still to throw (a RuntimeException, as {@code withRetry} rethrows a
     *  {@code ConditionalCheckFailedException}): the timer-path guard's test seam (F7.5, security g7 c3 S3). */
    private final Map<String, Integer> failNextUnchecked = new HashMap<>();
    /** Event ids whose every {@code open} throws (a fence whose write always fails; F7.5, security g7 c3 S1). */
    private final java.util.Set<String> poisonedOpens = new java.util.HashSet<>();
    /** Event ids whose every {@code open} throws an unchecked {@link IllegalStateException}. */
    private final java.util.Set<String> poisonedOpensUnchecked = new java.util.HashSet<>();

    public static InMemoryEpisodeStore register(String id) {
        InMemoryEpisodeStore s = new InMemoryEpisodeStore();
        REGISTRY.put(id, s);
        return s;
    }

    /** Serializable factory returning the registered instance for {@code id}. */
    public static EpisodeStore.Factory factory(String id) {
        return () -> REGISTRY.get(id);
    }

    /** The next {@code n} calls of {@code op} ("open", "promote", "close", "openMarkers", "putCoverage",
     *  "putUnconfirmedCarTrigger") throw. */
    public void failNext(String op, int n) {
        failNext.put(op, n);
    }

    /** The next {@code n} calls of {@code op} throw an unchecked {@link IllegalStateException}. */
    public void failNextUnchecked(String op, int n) {
        failNextUnchecked.put(op, n);
    }

    /** Every {@code open} of {@code eventId} throws {@link EpisodeStoreException} (counted as a call). */
    public void poisonOpen(String eventId) {
        poisonedOpens.add(eventId);
    }

    /** Every {@code open} of {@code eventId} throws an unchecked {@link IllegalStateException} (counted as a call). */
    public void poisonOpenUnchecked(String eventId) {
        poisonedOpensUnchecked.add(eventId);
    }

    private void enter(String op) throws EpisodeStoreException {
        calls.merge(op, 1, Integer::sum);
        Integer unchecked = failNextUnchecked.get(op);
        if (unchecked != null && unchecked > 0) {
            failNextUnchecked.put(op, unchecked - 1);
            throw new IllegalStateException("injected unchecked failure: " + op);
        }
        Integer left = failNext.get(op);
        if (left != null && left > 0) {
            failNext.put(op, left - 1);
            throw new EpisodeStoreException("injected failure: " + op, null);
        }
    }

    private static String k(String vehicleId, String episodeKey) {
        return vehicleId + "|" + episodeKey;
    }

    @Override
    public synchronized OpenResult open(Episode e, long nowMs) throws EpisodeStoreException {
        enter("open");
        if (poisonedOpens.contains(e.eventId)) throw new EpisodeStoreException("injected poison: open", null);
        if (poisonedOpensUnchecked.contains(e.eventId)) throw new IllegalStateException("injected unchecked poison");
        Map<String, MarkerRow> byEvent = markers.computeIfAbsent(e.vehicleId, v -> new HashMap<>());
        MarkerRow m = byEvent.get(e.eventId);
        if (m != null && m.status == Episode.Status.OPEN) {
            if (m.expiresAtMs >= nowMs) {
                return new OpenResult(OpenOutcome.ALREADY_OPEN, toMarker(e.vehicleId, e.eventId, m));
            }
            Stored old = episodes.get(k(e.vehicleId, m.episodeKey));
            if (old != null) {
                old.status = Episode.Status.EXPIRED;
                old.closedAtMs = nowMs;
            }
            m.status = Episode.Status.EXPIRED;
        }
        // Mirror DynamoDB's attribute_not_exists(episodeKey) condition on the episode Put (W7):
        // if the same episode key already exists (replay after restore), return EPISODE_EXISTS.
        if (episodes.containsKey(k(e.vehicleId, e.episodeKey))) {
            return new OpenResult(OpenOutcome.EPISODE_EXISTS, null);
        }
        MarkerRow n = new MarkerRow();
        n.episodeKey = e.episodeKey;
        n.status = Episode.Status.OPEN;
        n.notified = e.notified;
        n.expiresAtMs = e.expiresAtMs;
        n.form = e.form;
        n.openedAtCarMs = e.openedAtCarMs;
        n.ruleVersion = e.ruleVersion;
        byEvent.put(e.eventId, n);
        episodes.put(k(e.vehicleId, e.episodeKey), new Stored(e));
        return new OpenResult(OpenOutcome.OPENED, null);
    }

    @Override
    public synchronized boolean promote(String vehicleId, String eventId, String episodeKey, long notifiedAtMs)
            throws EpisodeStoreException {
        enter("promote");
        MarkerRow m = markers.getOrDefault(vehicleId, Collections.emptyMap()).get(eventId);
        if (m == null || m.status != Episode.Status.OPEN || !episodeKey.equals(m.episodeKey) || m.notified) {
            return false;
        }
        m.notified = true;
        Stored s = episodes.get(k(vehicleId, episodeKey));
        s.notified = true;
        s.notifiedAtMs = notifiedAtMs;
        return true;
    }

    @Override
    public synchronized boolean close(String vehicleId, String eventId, String episodeKey, Episode.Status status,
                                      long closedAtCarMs, long closedAtMs) throws EpisodeStoreException {
        enter("close");
        MarkerRow m = markers.getOrDefault(vehicleId, Collections.emptyMap()).get(eventId);
        if (m == null || m.status != Episode.Status.OPEN || !episodeKey.equals(m.episodeKey)) {
            return false;
        }
        m.status = status;
        Stored s = episodes.get(k(vehicleId, episodeKey));
        s.status = status;
        s.closedAtCarMs = closedAtCarMs;
        s.closedAtMs = closedAtMs;
        return true;
    }

    @Override
    public synchronized List<Marker> openMarkers(String vehicleId) throws EpisodeStoreException {
        enter("openMarkers");
        List<Marker> out = new ArrayList<>();
        for (Map.Entry<String, MarkerRow> e : markers.getOrDefault(vehicleId, Collections.emptyMap()).entrySet()) {
            if (e.getValue().status == Episode.Status.OPEN) out.add(toMarker(vehicleId, e.getKey(), e.getValue()));
        }
        return out;
    }

    @Override
    public synchronized void putCoverage(CoverageItem item) throws EpisodeStoreException {
        enter("putCoverage");
        coverageWrites.add(item);
    }

    @Override
    public synchronized void putUnconfirmedCarTrigger(UnconfirmedCarTrigger item) throws EpisodeStoreException {
        enter("putUnconfirmedCarTrigger");
        unconfirmedCarTriggers.add(item);
    }

    /** History items of unconfirmed car triggers (D6), in write order. */
    public synchronized List<UnconfirmedCarTrigger> unconfirmedCarTriggers() {
        return new ArrayList<>(unconfirmedCarTriggers);
    }

    private static Marker toMarker(String vehicleId, String eventId, MarkerRow m) {
        return new Marker(vehicleId, eventId, m.episodeKey, m.status, m.notified, m.expiresAtMs, m.form,
                m.openedAtCarMs, m.ruleVersion);
    }

    // ── Inspection for tests ────────────────────────────────────────────────

    /** Every episode of the car and event, in open order. */
    public synchronized List<Stored> episodes(String vehicleId, String eventId) {
        List<Stored> out = new ArrayList<>();
        for (Stored s : episodes.values()) {
            if (s.opened.vehicleId.equals(vehicleId) && s.opened.eventId.equals(eventId)) out.add(s);
        }
        return out;
    }

    /** How many episodes of the car and event were ever notified (the "exactly one notify" oracle). */
    public synchronized int notifiedCount(String vehicleId, String eventId) {
        int n = 0;
        for (Stored s : episodes(vehicleId, eventId)) if (s.notified) n++;
        return n;
    }

    public synchronized List<CoverageItem> coverageWrites() {
        return new ArrayList<>(coverageWrites);
    }

    /** Seeds an OPEN marker and its episode directly (a state written before a restart). */
    public synchronized void seedOpen(Episode e) {
        try {
            open(e, Long.MIN_VALUE);
        } catch (EpisodeStoreException ex) {
            throw new IllegalStateException(ex);
        }
        calls.merge("open", -1, Integer::sum);
    }

    /**
     * Closes an open episode directly (simulates operator/external close without going through the
     * normal {@link #close} path), so that the engine's next {@code promote} or {@code close}
     * call returns {@code false}, triggering rehydration. Task 2 test helper.
     */
    public synchronized void closeByOperator(String vehicleId, String eventId) {
        MarkerRow m = markers.getOrDefault(vehicleId, Collections.emptyMap()).get(eventId);
        if (m != null && m.status == Episode.Status.OPEN) {
            m.status = Episode.Status.CLEARED;
            Stored s = episodes.get(k(vehicleId, m.episodeKey));
            if (s != null) s.status = Episode.Status.CLEARED;
        }
    }
}
