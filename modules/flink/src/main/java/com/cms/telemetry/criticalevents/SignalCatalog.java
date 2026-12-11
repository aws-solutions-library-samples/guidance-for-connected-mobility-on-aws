// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import java.io.Serializable;
import java.util.*;

/**
 * The signal catalog as the engine needs it: IDs, units and the record fields each ID is read from (spec D2).
 * Implemented by T2.1; {@link EventRuleSource} (T2.2) builds it from a scan of {@code cms-{stage}-signal-catalog}.
 *
 * <p>Rules key on signal ID. A value is read from a preprocessed record only through {@link #fieldsFor}: the
 * row's {@code json_field}, then its {@code alternate_json_fields} in order, then the {@code json_field} of every
 * alias row ({@code alias_of_signal_id} = that ID). Never through {@code vss_path} or the record's
 * {@code signals} map, whose names change at the VSS rename (spec V3, V4).
 */
public final class SignalCatalog implements Serializable {
    private static final long serialVersionUID = 1L;

    /** One catalog row. */
    public static final class Entry implements Serializable {
        private static final long serialVersionUID = 1L;
        public final int id;
        public final String jsonField;
        public final List<String> alternateJsonFields;
        /** Catalog unit as stored (may be null or ""). */
        public final String unit;
        /** {@code alias_of_signal_id}, or null. */
        public final Integer aliasOfSignalId;
        /** {@code vss_path}; kept for diagnostics only, never used to read a value. */
        public final String vssPath;

        public Entry(int id, String jsonField, List<String> alternateJsonFields, String unit,
                     Integer aliasOfSignalId, String vssPath) {
            this.id = id;
            this.jsonField = jsonField;
            this.alternateJsonFields = alternateJsonFields == null ? List.of() : List.copyOf(alternateJsonFields);
            this.unit = unit;
            this.aliasOfSignalId = aliasOfSignalId;
            this.vssPath = vssPath;
        }
    }

    // Map from ID → Entry (only canonical entries, not alias entries)
    private final Map<Integer, Entry> byId;
    // Map from canonical ID → list of alias entries whose aliasOfSignalId == that ID
    private final Map<Integer, List<Entry>> aliasesFor;

    private SignalCatalog(Map<Integer, Entry> byId, Map<Integer, List<Entry>> aliasesFor) {
        this.byId = byId;
        this.aliasesFor = aliasesFor;
    }

    public static SignalCatalog of(Collection<Entry> entries) {
        Map<Integer, Entry> byId = new LinkedHashMap<>();
        Map<Integer, List<Entry>> aliasesFor = new HashMap<>();

        // First pass: collect canonical entries (aliasOfSignalId == null)
        for (Entry e : entries) {
            if (e.aliasOfSignalId == null) {
                byId.put(e.id, e);
            }
        }
        // Second pass: collect alias entries
        for (Entry e : entries) {
            if (e.aliasOfSignalId != null) {
                aliasesFor.computeIfAbsent(e.aliasOfSignalId, k -> new ArrayList<>()).add(e);
            }
        }
        return new SignalCatalog(Collections.unmodifiableMap(byId),
                Collections.unmodifiableMap(aliasesFor));
    }

    /** True when the scan returned no rows. The validator then refuses every rule (fail closed, spec D2). */
    public boolean isEmpty() {
        return byId.isEmpty();
    }

    /** Every catalog ID (passed to {@code ConditionParser.parse} as {@code catalogSignalIds}). */
    public Set<Integer> ids() {
        return byId.keySet();
    }

    /** Catalog unit of {@code id} as stored, or null when the ID or its unit is absent. */
    public String unitOf(int id) {
        Entry e = byId.get(id);
        return e == null ? null : e.unit;
    }

    /** Record fields for {@code id} in lookup order (see class doc); empty for an unknown ID. */
    public List<String> fieldsFor(int id) {
        Entry e = byId.get(id);
        if (e == null) return List.of();
        List<String> fields = new ArrayList<>();
        fields.add(e.jsonField);
        fields.addAll(e.alternateJsonFields);
        List<Entry> aliases = aliasesFor.getOrDefault(id, List.of());
        for (Entry alias : aliases) {
            fields.add(alias.jsonField);
        }
        return Collections.unmodifiableList(fields);
    }
}
