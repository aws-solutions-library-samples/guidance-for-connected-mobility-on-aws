// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import java.io.Serializable;
import java.util.List;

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
        /** Validated rules, enabled and disabled (the engine skips disabled ones). */
        public final List<EventRule> rules;
        public final SignalCatalog catalog;
        /** Rows refused at this load ({@code EventRulesRefused}). */
        public final int refusedCount;
        public final long loadedAtMs;

        public Snapshot(List<EventRule> rules, SignalCatalog catalog, int refusedCount, long loadedAtMs) {
            this.rules = List.copyOf(rules);
            this.catalog = catalog;
            this.refusedCount = refusedCount;
            this.loadedAtMs = loadedAtMs;
        }
    }
}
