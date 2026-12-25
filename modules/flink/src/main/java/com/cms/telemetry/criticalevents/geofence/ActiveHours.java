// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import java.io.Serializable;
import java.time.DayOfWeek;
import java.time.LocalTime;
import java.time.ZoneId;
import java.time.format.DateTimeFormatter;
import java.time.format.DateTimeParseException;
import java.util.EnumSet;
import java.util.List;
import java.util.Map;

/**
 * A rule's active-hours window (spec D3). T3.1 ships {@link #parse}, {@link #label} and {@link #crossesMidnight}
 * because {@link FenceRow#parse} needs them; {@link #contains} is T3.2's.
 */
public final class ActiveHours implements Serializable {
    private static final long serialVersionUID = 1L;

    private static final DateTimeFormatter HH_MM = DateTimeFormatter.ofPattern("HH:mm")
            .withResolverStyle(java.time.format.ResolverStyle.STRICT);  // SMART accepts "24:00"
    private static final Map<String, DayOfWeek> DAYS = Map.of(
            "MON", DayOfWeek.MONDAY, "TUE", DayOfWeek.TUESDAY, "WED", DayOfWeek.WEDNESDAY,
            "THU", DayOfWeek.THURSDAY, "FRI", DayOfWeek.FRIDAY, "SAT", DayOfWeek.SATURDAY,
            "SUN", DayOfWeek.SUNDAY);

    private final EnumSet<DayOfWeek> days;
    private final LocalTime start;
    private final LocalTime end;

    private ActiveHours(EnumSet<DayOfWeek> days, LocalTime start, LocalTime end) {
        this.days = days;
        this.start = start;
        this.end = end;
    }

    /** days: "MON".."SUN" (non-empty); start/end "HH:MM" 24 h, start != end. IllegalArgumentException otherwise. */
    public static ActiveHours parse(List<String> days, String start, String end) {
        if (days == null || days.isEmpty()) throw new IllegalArgumentException("active_hours days must be non-empty");
        EnumSet<DayOfWeek> set = EnumSet.noneOf(DayOfWeek.class);
        for (String d : days) {
            DayOfWeek dow = d == null ? null : DAYS.get(d);
            if (dow == null) throw new IllegalArgumentException("active_hours day must be MON..SUN, got " + d);
            set.add(dow);
        }
        LocalTime s = time(start, "start");
        LocalTime e = time(end, "end");
        if (s.equals(e)) throw new IllegalArgumentException("active_hours start must differ from end");
        return new ActiveHours(set, s, e);
    }

    private static LocalTime time(String v, String field) {
        if (v == null || v.length() != 5) throw new IllegalArgumentException("active_hours " + field + " must be HH:MM");
        try {
            return LocalTime.parse(v, HH_MM);
        } catch (DateTimeParseException e) {
            throw new IllegalArgumentException("active_hours " + field + " must be HH:MM");
        }
    }

    /**
     * Converts epochMs to local time in zone. Start inclusive, end exclusive. A midnight-crossing window belongs to
     * the day it starts (MON 20:00-06:00 covers Tue 02:00, not Mon 02:00). Skipped spring-forward local times are
     * never produced by an instant, so they are outside; repeated fall-back local times compare as local times, so
     * both occurrences are inside.
     */
    public boolean contains(long epochMs, ZoneId zone) {
        java.time.LocalDateTime local = java.time.LocalDateTime.ofInstant(java.time.Instant.ofEpochMilli(epochMs), zone);
        LocalTime t = local.toLocalTime();
        DayOfWeek day = local.getDayOfWeek();
        if (!crossesMidnight()) {
            return days.contains(day) && !t.isBefore(start) && t.isBefore(end);
        }
        if (!t.isBefore(start)) return days.contains(day);       // evening part, started today
        if (t.isBefore(end)) return days.contains(day.minus(1)); // morning part, started yesterday
        return false;
    }

    public boolean crossesMidnight() {
        return end.isBefore(start);
    }

    /** The window's local start time. */
    public LocalTime start() { return start; }

    /** The window's local end time (on the next day when {@link #crossesMidnight}). */
    public LocalTime end() { return end; }

    /** True when a window starts on {@code day}. */
    public boolean startsOn(DayOfWeek day) { return days.contains(day); }

    /** "20:00-06:00". */
    public String label() {
        return HH_MM.format(start) + "-" + HH_MM.format(end);
    }
}
