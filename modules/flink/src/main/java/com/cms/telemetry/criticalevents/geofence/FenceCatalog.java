// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.io.Serializable;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * The {@code family: geofence} catalog rows the engine needs at open time (spec D8, T4.1b): per {@code event_id},
 * {@code enabled} (the per-type kill switch, call 52), {@code severity}, {@code delivery} and {@code addressee}.
 * Built by {@link FenceSource} on each load from the same rows as {@link FenceRuleBounds}. A row without a boolean
 * {@code enabled} is disabled (fail closed). Never throws.
 */
public final class FenceCatalog implements Serializable {
    private static final long serialVersionUID = 1L;

    public static final String FAMILY = "geofence";
    public static final FenceCatalog EMPTY = new FenceCatalog(new LinkedHashMap<>());

    /** One catalog row's open-time fields; any of severity/delivery/addressee may be null when the row omits it. */
    public static final class Row implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String eventId;
        public final boolean enabled;
        public final String severity;
        public final String delivery;
        public final String addressee;
        /** Geofencing T7.2: the row carries a {@code car_form} map. */
        public final boolean hasCarForm;
        /** The {@code car_form.postTriggerCollectionDuration} (ms), or -1 when absent or not a whole number. */
        public final long carPostTriggerMs;

        public Row(String eventId, boolean enabled, String severity, String delivery, String addressee) {
            this(eventId, enabled, severity, delivery, addressee, false, -1L);
        }

        public Row(String eventId, boolean enabled, String severity, String delivery, String addressee,
                   boolean hasCarForm, long carPostTriggerMs) {
            this.eventId = eventId;
            this.enabled = enabled;
            this.severity = severity;
            this.delivery = delivery;
            this.addressee = addressee;
            this.hasCarForm = hasCarForm;
            this.carPostTriggerMs = carPostTriggerMs;
        }
    }

    private final LinkedHashMap<String, Row> rows;

    private FenceCatalog(LinkedHashMap<String, Row> rows) {
        this.rows = rows;
    }

    /** Rows with {@code family: geofence} and an {@code event_id}; every other row is ignored. */
    public static FenceCatalog fromCatalogRows(List<Map<String, AttributeValue>> items) {
        LinkedHashMap<String, Row> m = new LinkedHashMap<>();
        if (items == null) return new FenceCatalog(m);
        for (Map<String, AttributeValue> item : items) {
            if (item == null || !FAMILY.equals(str(item, "family"))) continue;
            String eventId = str(item, "event_id");
            if (eventId == null) continue;
            AttributeValue en = item.get("enabled");
            boolean enabled = en != null && Boolean.TRUE.equals(en.bool());
            AttributeValue car = item.get("car_form");
            boolean hasCarForm = car != null && car.hasM();
            m.put(eventId, new Row(eventId, enabled, str(item, "severity"), str(item, "delivery"),
                    str(item, "addressee"), hasCarForm, hasCarForm ? postTriggerMs(car.m()) : -1L));
        }
        return new FenceCatalog(m);
    }

    /** The row for {@code eventId}, or null when the catalog has none. */
    public Row row(String eventId) {
        return eventId == null ? null : rows.get(eventId);
    }

    /** True only when the row exists and {@code enabled} is true. */
    public boolean enabled(String eventId) {
        Row r = row(eventId);
        return r != null && r.enabled;
    }

    public int size() { return rows.size(); }

    /** {@code postTriggerCollectionDuration} as a whole number of ms, or -1 (absent, not a number, fractional). */
    static long postTriggerMs(Map<String, AttributeValue> car) {
        AttributeValue v = car.get("postTriggerCollectionDuration");
        if (v == null || v.n() == null) return -1L;
        try {
            return new java.math.BigDecimal(v.n()).longValueExact();
        } catch (ArithmeticException | NumberFormatException e) {
            return -1L;
        }
    }

    private static String str(Map<String, AttributeValue> item, String k) {
        AttributeValue v = item.get(k);
        return v == null ? null : v.s();
    }
}
