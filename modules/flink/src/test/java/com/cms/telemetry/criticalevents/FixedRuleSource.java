// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;

/**
 * Test {@link RuleSource} returning a snapshot the test controls (architect-owned shared fixture). The snapshot lives
 * in a static registry keyed by id so the serialized operator sees the test's updates (rule-version tests).
 */
public final class FixedRuleSource implements RuleSource {
    private static final long serialVersionUID = 1L;
    private static final Map<String, Snapshot> REGISTRY = new ConcurrentHashMap<>();

    private final String id;

    private FixedRuleSource(String id) {
        this.id = id;
    }

    public static FixedRuleSource of(String id, SignalCatalog catalog, List<EventRule> rules) {
        set(id, catalog, rules);
        return new FixedRuleSource(id);
    }

    /** A source reading the snapshot already registered under {@code id} (used after a restart). */
    public static FixedRuleSource ref(String id) {
        if (!REGISTRY.containsKey(id)) throw new IllegalStateException("no snapshot registered for " + id);
        return new FixedRuleSource(id);
    }

    /** Replaces the snapshot seen from the next record on. */
    public static void set(String id, SignalCatalog catalog, List<EventRule> rules) {
        REGISTRY.put(id, new Snapshot(rules, catalog, 0, 0L));
    }

    @Override
    public void open() {
        // nothing to load
    }

    @Override
    public Snapshot peek() {
        return REGISTRY.get(id);
    }

    @Override
    public Snapshot current(long nowMs) {
        return REGISTRY.get(id);
    }
}
