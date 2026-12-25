// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
/*
 * Pure plan function for FWE Last Known State state-template synchronisation.
 *
 * Implements spec .kiro/specs/2026-12-01-fwe-last-known-state § D6 steps 1-3 and 5.
 * No clock reads, no I/O.  Called from the CampaignSyncProcessor check-in handler
 * (T3.2b) in its own try/catch after the campaign path.
 *
 * Uses:
 *   StateTemplateSyncIds.syncId   — sync ID computation (spec § D2)
 *   StateTemplatesProto            — generated from modules/flink/src/main/proto/state_templates.proto
 */
package com.cms.telemetry;

import com.cms.telemetry.proto.StateTemplatesProto;

import java.util.ArrayList;
import java.util.Collections;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;

/**
 * Pure plan function for Last Known State state-template synchronisation.
 *
 * <p>All types are immutable. The public methods {@link #plan} have no side effects.
 */
public final class StateTemplateSync {

    private StateTemplateSync() {}

    // ── Throttle / back-off constants (spec § D6 step 3) ────────────────────
    /** At least 15 s (3 check-ins at 5 s each) must have elapsed since the last send. */
    static final long MIN_SEND_INTERVAL_MS  = 15_000L;
    /** After {@link #BACKOFF_THRESHOLD} unconfirmed sends, wait 5 min between retries. */
    static final long BACKOFF_INTERVAL_MS   = 300_000L;
    /** Number of unconfirmed sends that triggers back-off. */
    static final int  BACKOFF_THRESHOLD     = 3;
    /** FleetWise per-car template limit (spec § D4). */
    static final int  MAX_TEMPLATES         = 20;
    /** Entries in the sent map older than 24 h are dropped (unless still kept or held). */
    static final long SENT_MAP_TTL_MS       = 24L * 3_600_000L;

    // ── Nested immutable types ───────────────────────────────────────────────

    /**
     * One entry in the caller's desired-template list.
     *
     * <p>Built-ins are sorted before non-built-ins (spec § D4). Within each tier
     * templates are ordered by {@code assignedAt} ascending, with ties broken by name.
     */
    public static final class Desired {
        public final String name;
        public final List<Integer> signalIds;
        /** {@code null} = on-change strategy; non-null = periodic with this period (ms). */
        public final Long periodMs;
        public final boolean builtIn;
        public final long assignedAt;

        public Desired(String name, List<Integer> signalIds, Long periodMs,
                       boolean builtIn, long assignedAt) {
            this.name       = name;
            this.signalIds  = Collections.unmodifiableList(new ArrayList<>(signalIds));
            this.periodMs   = periodMs;
            this.builtIn    = builtIn;
            this.assignedAt = assignedAt;
        }
    }

    /**
     * One entry in the {@link SyncRecord#sent} map, keyed by sync ID.
     */
    public static final class SentEntry {
        /** Template name that was sent under this sync ID. */
        public final String template;
        /** Sorted, de-duplicated signal IDs that were sent with this entry. */
        public final List<Integer> signalIds;
        /** Decoder-manifest sync ID named in the message that introduced this entry. */
        public final String manifest;
        /** Epoch-ms of the send. */
        public final long sentAt;

        public SentEntry(String template, List<Integer> signalIds,
                         String manifest, long sentAt) {
            this.template  = template;
            this.signalIds = Collections.unmodifiableList(new ArrayList<>(signalIds));
            this.manifest  = manifest;
            this.sentAt    = sentAt;
        }
    }

    /**
     * Per-car SYNC state persisted in {@code cms-{stage}-lks-vehicle-state} (DynamoDB pk=vin,
     * sk=SYNC).  Read and written by {@link #plan} through its parameters and return value;
     * the DynamoDB layer (T3.2a) owns serialisation.
     */
    public static final class SyncRecord {
        /** Version field of the last {@code StateTemplates} message sent to this car. */
        public final long lastVersion;
        /** Epoch-ms of the last send, or 0 if never sent. */
        public final long lastSentAt;
        /** {@code decoder_manifest_sync_id} of the last sent message, or {@code null} if never sent. */
        public final String lastSentManifest;
        /** Sync IDs currently held by the car (from its last check-in), filtered to {@code lks:}. */
        public final Set<String> heldIds;
        /** Epoch-ms when held went from empty to non-empty; 0 if never non-empty. */
        public final long heldSince;
        /**
         * Number of sent messages the car has not yet confirmed by holding the
         * expected set of IDs. Reset to 0 when {@code heldIds == keptIds}.
         * Triggers back-off at {@link #BACKOFF_THRESHOLD}.
         */
        public final int unconfirmedSends;
        /**
         * Map from sync ID to {@link SentEntry}: every ID CMS has sent this car within
         * the last 24 h, plus any ID currently kept or held.  Consulted by the ingest Lambda
         * (T2.2b) to validate incoming data.
         */
        public final Map<String, SentEntry> sent;

        public SyncRecord(long lastVersion, long lastSentAt, String lastSentManifest,
                          Set<String> heldIds, long heldSince, int unconfirmedSends,
                          Map<String, SentEntry> sent) {
            this.lastVersion       = lastVersion;
            this.lastSentAt        = lastSentAt;
            this.lastSentManifest  = lastSentManifest;
            this.heldIds           = Collections.unmodifiableSet(new HashSet<>(heldIds));
            this.heldSince         = heldSince;
            this.unconfirmedSends  = unconfirmedSends;
            this.sent              = Collections.unmodifiableMap(new LinkedHashMap<>(sent));
        }
    }

    /**
     * Result produced by {@link #plan}.
     */
    public static final class Plan {
        /**
         * Serialised {@link StateTemplatesProto.StateTemplates} bytes to publish on
         * {@code cms/fleetwise/vehicles/{vin}/last_known_states/config}, or {@code null}
         * when nothing needs to be sent.
         */
        public final byte[] message;
        /** Updated car record to persist as the SYNC item. */
        public final SyncRecord next;
        /**
         * Templates selected to send to this car (up to {@link #MAX_TEMPLATES}), in
         * D4's sort order: built-ins first, then by {@link Desired#assignedAt}, ties
         * by name.
         */
        public final List<Desired> kept;
        /** Templates past the cap; maps name → human-readable not-sent reason. */
        public final Map<String, String> notSent;
        /** Sync ID for each kept template; maps name → sync ID. */
        public final Map<String, String> syncIdByName;

        public Plan(byte[] message, SyncRecord next, List<Desired> kept,
                    Map<String, String> notSent, Map<String, String> syncIdByName) {
            this.message      = message;
            this.next         = next;
            this.kept         = Collections.unmodifiableList(new ArrayList<>(kept));
            this.notSent      = Collections.unmodifiableMap(new LinkedHashMap<>(notSent));
            this.syncIdByName = Collections.unmodifiableMap(new LinkedHashMap<>(syncIdByName));
        }
    }

    // ── Public API ───────────────────────────────────────────────────────────

    /**
     * Plan the next state-template synchronisation for one car.
     *
     * <p>Delegates to {@link #plan(List, Set, String, Set, SyncRecord, long)} with
     * {@code decodableSignalIds = null} (no decodable filter applied).
     *
     * @param desired        desired templates for this car (built-ins plus assignments)
     * @param checkinDocs    document IDs from the car's check-in (may include non-LKS campaign IDs)
     * @param manifestSyncId decoder-manifest sync ID CMS is currently sending to this car
     * @param previous       persisted SYNC record for this car; {@code null} if no prior record
     * @param now            current epoch-ms (injected; never read from the system clock)
     * @return plan containing the message bytes (or {@code null}) and the next SYNC record
     */
    public static Plan plan(
            List<Desired> desired,
            Set<String> checkinDocs,
            String manifestSyncId,
            SyncRecord previous,
            long now) {
        return plan(desired, checkinDocs, manifestSyncId, null, previous, now);
    }

    /**
     * Plan the next state-template synchronisation for one car.
     *
     * <p>Implements spec § D6 steps 1-3 and 5:
     * <ol>
     *   <li>Decodable filter (spec § D5): when {@code decodableSignalIds} is non-null, desired
     *       templates whose signal set has no intersection with the decodable set are added to
     *       {@link Plan#notSent} with reason "no signal in this car's decoder manifest" and
     *       are excluded from the per-car cap.  Pass {@code null} to skip the filter.</li>
     *   <li>Cap the remaining desired set at {@link #MAX_TEMPLATES} in D4's order.</li>
     *   <li>Determine the held set from {@code checkinDocs} (entries starting with {@code "lks:"}).</li>
     *   <li>Decide whether to send: when held ≠ kept IDs, or manifest differs from last sent, or
     *       no prior record, subject to the 15 s cooldown and 3-send back-off.</li>
     *   <li>Build the diff: add = kept templates not held (or all kept after a manifest change/no record);
     *       remove = held IDs no longer kept. Never produce an empty diff.</li>
     *   <li>Return the serialised {@code StateTemplates} message (or {@code null}) and the updated
     *       {@link SyncRecord}.</li>
     * </ol>
     *
     * <p>If {@link StateTemplateSyncIds#syncId} throws for a kept template, that template is moved
     * to {@link Plan#notSent} with the exception message rather than aborting the whole plan.
     *
     * @param desired             desired templates for this car (built-ins plus assignments)
     * @param checkinDocs         document IDs from the car's check-in (may include non-LKS IDs)
     * @param manifestSyncId      decoder-manifest sync ID CMS is currently sending to this car
     * @param decodableSignalIds  car's decodable signal IDs; {@code null} = no decodable filter
     * @param previous            persisted SYNC record for this car; {@code null} if no prior record
     * @param now                 current epoch-ms (injected; never read from the system clock)
     * @return plan containing the message bytes (or {@code null}) and the next SYNC record
     */
    public static Plan plan(
            List<Desired> desired,
            Set<String> checkinDocs,
            String manifestSyncId,
            Set<Integer> decodableSignalIds,
            SyncRecord previous,
            long now) {

        // ── Pre-step 0: held signals (fail closed; CampaignSchemeValidator.HELD_SIGNALS) ──
        // A template naming a held signal is not sent (prompt 311: 4464's sign is not settled).
        List<Desired> unheld = new ArrayList<>();
        final Map<String, String> notSentHeld = new LinkedHashMap<>();
        for (Desired d : desired) {
            Integer heldId = null;
            for (int sigId : d.signalIds) {
                if (CampaignSchemeValidator.HELD_SIGNALS.containsKey(sigId)) { heldId = sigId; break; }
            }
            if (heldId == null) {
                unheld.add(d);
            } else {
                notSentHeld.put(d.name, "signal " + heldId + " is on hold ("
                        + CampaignSchemeValidator.HELD_SIGNALS.get(heldId) + ")");
            }
        }
        desired = unheld;

        // ── Pre-step: decodable filter (spec § D5) ───────────────────────────
        // Templates with no signal in the car's decoder manifest are excluded from
        // the cap and go directly to notSent (reason: "no signal in this car's decoder manifest").
        final List<Desired> effectiveDesired;
        final Map<String, String> notSentDecodable = new LinkedHashMap<>(notSentHeld);
        if (decodableSignalIds != null) {
            List<Desired> filtered = new ArrayList<>();
            for (Desired d : desired) {
                boolean hasDecodable = false;
                for (int sigId : d.signalIds) {
                    if (decodableSignalIds.contains(sigId)) {
                        hasDecodable = true;
                        break;
                    }
                }
                if (hasDecodable) {
                    filtered.add(d);
                } else {
                    notSentDecodable.put(d.name,
                            "no signal in this car's decoder manifest");
                }
            }
            effectiveDesired = filtered;
        } else {
            effectiveDesired = desired;
        }

        // ── Step 1: sort in D4's order ───────────────────────────────────────
        // Built-ins first, then by assignedAt ascending, ties broken by name.
        List<Desired> sorted = new ArrayList<>(effectiveDesired);
        sorted.sort((a, b) -> {
            if (a.builtIn != b.builtIn) {
                return a.builtIn ? -1 : 1;
            }
            int cmpAt = Long.compare(a.assignedAt, b.assignedAt);
            if (cmpAt != 0) return cmpAt;
            return a.name.compareTo(b.name);
        });

        // notSent starts with decodable-filtered entries; syncId-exception and cap-exceeded
        // entries are added below.
        Map<String, String> notSent = new LinkedHashMap<>(notSentDecodable);

        // ── Step 2: compute sync IDs before capping ──────────────────────────
        // A template whose syncId computation throws (empty signal list, invalid name,
        // period out of range) goes to notSent before the cap is applied, so it does not
        // consume a cap slot (spec § D6 Suggestion 6).
        Map<String, String> allSyncIds          = new LinkedHashMap<>();
        Map<String, List<Integer>> allNormedSigs = new LinkedHashMap<>();
        List<Desired> validSorted               = new ArrayList<>();
        for (Desired d : sorted) {
            try {
                List<Integer> normed = StateTemplateSyncIds.normalizeSignalIds(d.signalIds);
                allNormedSigs.put(d.name, normed);
                allSyncIds.put(d.name,
                        StateTemplateSyncIds.syncId(d.name, d.signalIds, d.periodMs));
                validSorted.add(d);
            } catch (IllegalArgumentException e) {
                notSent.put(d.name, e.getMessage());
            }
        }

        // Cap the valid templates at MAX_TEMPLATES.
        List<Desired> kept;
        if (validSorted.size() <= MAX_TEMPLATES) {
            kept = validSorted;
        } else {
            kept = new ArrayList<>(validSorted.subList(0, MAX_TEMPLATES));
            for (int i = MAX_TEMPLATES; i < validSorted.size(); i++) {
                notSent.put(validSorted.get(i).name, "per-car limit of 20 exceeded");
            }
        }

        // syncIdByName and normedSignals restricted to the kept set.
        Map<String, String> syncIdByName         = new LinkedHashMap<>();
        Map<String, List<Integer>> normedSignals = new LinkedHashMap<>();
        for (Desired d : kept) {
            syncIdByName.put(d.name, allSyncIds.get(d.name));
            normedSignals.put(d.name, allNormedSigs.get(d.name));
        }

        Set<String> keptIds = new HashSet<>(syncIdByName.values());

        // ── Step 3: held set — only lks: prefixed documents ──────────────────
        Set<String> heldIds = new HashSet<>();
        for (String doc : checkinDocs) {
            if (doc.startsWith("lks:")) {
                heldIds.add(doc);
            }
        }

        // ── Step 4: decide whether to send ───────────────────────────────────
        boolean noRecord        = previous == null;
        boolean manifestChanged = noRecord || !manifestSyncId.equals(previous.lastSentManifest);
        boolean idsDiffer       = !keptIds.equals(heldIds);
        boolean needsSync       = idsDiffer || manifestChanged;  // noRecord ⊆ manifestChanged

        long sinceLastSend = noRecord ? Long.MAX_VALUE : (now - previous.lastSentAt);
        boolean cooldownOk = sinceLastSend >= MIN_SEND_INTERVAL_MS;

        // Back-off after BACKOFF_THRESHOLD unconfirmed sends (spec § D6 step 3).
        boolean backoffActive = !noRecord && previous.unconfirmedSends >= BACKOFF_THRESHOLD;
        boolean backoffOk     = !backoffActive || sinceLastSend >= BACKOFF_INTERVAL_MS;

        boolean doSend = needsSync && cooldownOk && backoffOk;

        // ── Step 5: build add/remove; skip empty diffs ───────────────────────
        byte[] message  = null;
        Set<String> addedIds = Collections.emptySet();

        if (doSend) {
            Set<String> addIds;
            if (manifestChanged || noRecord) {
                // Manifest change (or no record): re-add every kept template so FWE
                // binds each one to the new manifest.  The ID is unchanged; the cloud
                // must resend it because FWE v1.3.5 ignores a re-sent ID whose manifest
                // it already holds (spec § D2).
                addIds = new HashSet<>(keptIds);
            } else {
                // Normal case: add only the templates the car doesn't hold.
                addIds = new HashSet<>();
                for (String id : keptIds) {
                    if (!heldIds.contains(id)) {
                        addIds.add(id);
                    }
                }
            }

            // Remove IDs no longer in the kept set.
            Set<String> removeIds = new HashSet<>(heldIds);
            removeIds.removeAll(keptIds);

            // Never send an empty diff — FWE refuses it.
            if (addIds.isEmpty() && removeIds.isEmpty()) {
                doSend = false;
            } else {
                long version = noRecord
                        ? now
                        : Math.max(now, previous.lastVersion + 1);

                StateTemplatesProto.StateTemplates.Builder stBuilder =
                        StateTemplatesProto.StateTemplates.newBuilder()
                                .setVersion(version)
                                .setDecoderManifestSyncId(manifestSyncId);

                // Add templates in D4's order (preserved from the kept list).
                for (Desired d : kept) {
                    String sid = syncIdByName.get(d.name);
                    if (addIds.contains(sid)) {
                        StateTemplatesProto.StateTemplateInformation.Builder tiBuilder =
                                StateTemplatesProto.StateTemplateInformation.newBuilder()
                                        .setStateTemplateSyncId(sid);

                        if (d.periodMs == null) {
                            tiBuilder.setOnChangeUpdateStrategy(
                                    StateTemplatesProto.OnChangeUpdateStrategy.getDefaultInstance());
                        } else {
                            tiBuilder.setPeriodicUpdateStrategy(
                                    StateTemplatesProto.PeriodicUpdateStrategy.newBuilder()
                                            .setPeriodMs(d.periodMs).build());
                        }

                        for (int sigId : normedSignals.get(d.name)) {
                            tiBuilder.addSignalIds(sigId);
                        }

                        stBuilder.addStateTemplatesToAdd(tiBuilder.build());
                    }
                }

                // Remove IDs (sorted for deterministic output).
                List<String> sortedRemove = new ArrayList<>(removeIds);
                Collections.sort(sortedRemove);
                for (String sid : sortedRemove) {
                    stBuilder.addStateTemplateSyncIdsToRemove(sid);
                }

                message  = stBuilder.build().toByteArray();
                addedIds = addIds;
            }
        }

        // ── Step 6: build the updated SyncRecord ─────────────────────────────

        // heldSince: set to now only when the held set transitions from empty to non-empty.
        long heldSince;
        if (noRecord) {
            heldSince = heldIds.isEmpty() ? 0L : now;
        } else {
            heldSince = (previous.heldIds.isEmpty() && !heldIds.isEmpty())
                    ? now
                    : previous.heldSince;
        }

        // Update last* fields on a successful send.
        long   lastVersion      = noRecord ? 0L  : previous.lastVersion;
        long   lastSentAt       = noRecord ? 0L  : previous.lastSentAt;
        String lastSentManifest = noRecord ? null : previous.lastSentManifest;

        if (doSend) {
            lastVersion     = noRecord ? now : Math.max(now, previous.lastVersion + 1);
            lastSentAt      = now;
            lastSentManifest = manifestSyncId;
        }

        // unconfirmedSends: 0 when the car confirms (held == kept), +1 on send.
        int unconfirmedSends;
        if (keptIds.equals(heldIds)) {
            unconfirmedSends = 0;
        } else if (doSend) {
            unconfirmedSends = (noRecord ? 0 : previous.unconfirmedSends) + 1;
        } else {
            unconfirmedSends = noRecord ? 0 : previous.unconfirmedSends;
        }

        // sent map: evict entries older than 24 h unless the ID is still kept or held.
        Map<String, SentEntry> newSent = new LinkedHashMap<>();
        if (!noRecord && previous.sent != null) {
            long threshold = now - SENT_MAP_TTL_MS;
            for (Map.Entry<String, SentEntry> e : previous.sent.entrySet()) {
                String    sid = e.getKey();
                SentEntry se  = e.getValue();
                if (se.sentAt >= threshold || keptIds.contains(sid) || heldIds.contains(sid)) {
                    newSent.put(sid, se);
                }
            }
        }

        // Add a fresh entry for each ID added in this send.
        if (doSend) {
            for (Desired d : kept) {
                String sid = syncIdByName.get(d.name);
                if (addedIds.contains(sid)) {
                    newSent.put(sid, new SentEntry(
                            d.name, normedSignals.get(d.name), manifestSyncId, now));
                }
            }
        }

        SyncRecord next = new SyncRecord(
                lastVersion,
                lastSentAt,
                lastSentManifest,
                heldIds,
                heldSince,
                unconfirmedSends,
                newSent
        );

        return new Plan(message, next, kept, notSent, syncIdByName);
    }
}
