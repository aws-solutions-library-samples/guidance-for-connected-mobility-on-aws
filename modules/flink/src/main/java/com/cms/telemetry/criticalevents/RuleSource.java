// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.io.Serializable;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;

/**
 * Where the engine gets its rules (spec D2). The engine calls {@link #open} once in {@code open()} and
 * {@link #current} on every record with the operator's processing time. {@link EventRuleSource} (T2.2) is the
 * DynamoDB implementation; tests use a fixed in-memory source.
 */
public interface RuleSource extends Serializable {

    /** Loads the first snapshot. Must not throw for bad rows (they are refused and counted). */
    void open() throws Exception;

    /** The current snapshot; reloads first when the refresh interval has passed at {@code nowMs}. Never null. */
    Snapshot current(long nowMs);

    /**
     * The snapshot loaded by {@link #open} or the last reload, without reloading or starting the refresh interval;
     * null when the source can't say. The engine reads it once in {@code open()} so its
     * {@code CriticalEventRulesLoaded} gauge is right before the first record (no false zero-rules alarm on a quiet
     * fleet).
     */
    default Snapshot peek() { return null; }

    /** One load of the rules table and the signal catalog. */
    final class Snapshot {
        private static final Logger LOG = LoggerFactory.getLogger(RuleSource.class);
        /** Validated rules, enabled and disabled (the engine skips disabled ones). */
        public final List<EventRule> rules;
        public final SignalCatalog catalog;
        /**
         * Rows refused at this load ({@code EventRulesRefused}), plus every enabled row of an inconsistent onset key
         * (see {@link #checkOnsets}).
         */
        public final int refusedCount;
        public final long loadedAtMs;
        /**
         * Per consistent onset key, the configuration its tracker alerts under (security g6 c3 W1 (b)): the shared
         * {@code severity_hint} and {@code clear.max_open_ms} plus the sorted enabled event ids. A key whose enabled
         * rows disagree is absent here and listed in {@link #onsetSuppressionOff}.
         */
        public final Map<String, String> onsetFingerprints;
        /** Onset keys whose enabled rows disagree: trackers still update and reset, but never suppress or mark. */
        public final Set<String> onsetSuppressionOff;
        /**
         * Every onset key some row declares ({@code once_per_onset_of}), enabled or disabled, consistent or not
         * (security g6 c4 W1): the engine feeds these keys' trackers and deletes a car's trackers of any other key.
         */
        public final Set<String> onsetKeys;

        public Snapshot(List<EventRule> rules, SignalCatalog catalog, int refusedCount, long loadedAtMs) {
            this.rules = List.copyOf(rules);
            Map<String, String> fps = new LinkedHashMap<>();
            Set<String> off = new HashSet<>();
            int inconsistent = checkOnsets(this.rules, fps, off);
            this.onsetFingerprints = Map.copyOf(fps);
            this.onsetSuppressionOff = Set.copyOf(off);
            Set<String> keys = new HashSet<>();
            for (EventRule r : this.rules) if (r.oncePerOnsetOf != -1) keys.add(CriticalEventEngine.onsetKey(r));
            this.onsetKeys = Set.copyOf(keys);
            this.catalog = catalog;
            this.refusedCount = refusedCount + inconsistent;
            this.loadedAtMs = loadedAtMs;
        }

        /** True when the key's enabled rows disagree, so its onset suppression is off at this load. */
        public boolean onsetSuppressionOff(String onsetKey) {
            return onsetSuppressionOff.contains(onsetKey);
        }

        /**
         * Cross-row check of {@code once_per_onset_of} (security g6 c2 W1). The enabled rows of one
         * {@link CriticalEventEngine#onsetKey onset key} share one {@link OnsetTracker}, and the first notified
         * episode of any of them fixes the window that suppresses the rest, so a sibling with a lower severity or a
         * shorter {@code clear.max_open_ms} would silence the P0 rows. A key is consistent only when every enabled row
         * in it has the same {@code severity_hint} and the same {@code max_open_ms} (every form); it gets a
         * fingerprint in {@code fingerprints}. An inconsistent key goes to {@code suppressionOff}: its rows keep the
         * field, so the tracker still sees every reading and reset (security g6 c3 W1 (a); disabled rows feed it
         * too, c4 W1), but they alert and never
         * suppress, failing toward alerting. One WARN per key names the event ids, and each such row is counted in
         * {@code EventRulesRefused}.
         *
         * @return the number of enabled rows of inconsistent keys
         */
        static int checkOnsets(List<EventRule> rules, Map<String, String> fingerprints, Set<String> suppressionOff) {
            Map<String, List<EventRule>> byKey = new LinkedHashMap<>();
            for (EventRule r : rules) {
                if (r.oncePerOnsetOf == -1 || !r.enabled) continue;
                byKey.computeIfAbsent(CriticalEventEngine.onsetKey(r), k -> new ArrayList<>()).add(r);
            }
            int inconsistent = 0;
            for (Map.Entry<String, List<EventRule>> e : byKey.entrySet()) {
                Set<String> severities = new HashSet<>();
                Set<Long> maxOpen = new HashSet<>();
                List<String> ids = new ArrayList<>();
                for (EventRule r : e.getValue()) {
                    severities.add(r.severityHint);
                    ids.add(r.eventId);
                    for (EventRule.Form f : r.forms) maxOpen.add(f.clear == null ? null : f.clear.maxOpenMs);
                }
                if (severities.size() <= 1 && maxOpen.size() <= 1) {
                    List<String> sorted = new ArrayList<>(ids);
                    Collections.sort(sorted);
                    fingerprints.put(e.getKey(), severities.iterator().next() + "|" + maxOpen.iterator().next()
                            + "|" + String.join(",", sorted));
                    continue;
                }
                suppressionOff.add(e.getKey());
                inconsistent += ids.size();
                LOG.warn("RuleSource: once_per_onset_of key {} has rows with different severity_hint or "
                        + "clear.max_open_ms; onset suppression off for {}", e.getKey(), ids);
            }
            return inconsistent;
        }
    }
}
